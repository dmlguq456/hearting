'use strict';
// Geometry and paint only. The existing question controller owns drafts/effects.
// 11-15 (panel polish 4, spec rule 47): how the open panel shows that this session runs, picked by
// the setting `rule motion` (`rule`, the default; `border`; `scanners`; `off`), and the values to tune.
// `rule`: the outer frame stands still and lit at step BORDER_LIT of `FACES.*.orbit` (0 the brightest;
// a still idle frame is its harness's color one step back, `FACES.*.rest`), and a light passes over the head rule: RULE_PEAK brightest
// cells in its middle and RULE_FADE cells on each side one shade down each, out past one end and back
// in RULE_SCAN spinner frames (100 ms each: 26 = 2.6 s), then the dark rule rests RULE_REST frames
// (10 = 1 s) and the light comes in again on the same side.
const RULE_PEAK=5,RULE_FADE=4,RULE_SCAN=26,RULE_REST=10,BORDER_LIT=1;
// 11-16 (the person: "스캐너가 가속도가 붙는 방식이 아니네? 등속으로 오가는거 좀 거슬리네"): the light slows toward the
// ends it turns at and runs fastest in the middle, like a pendulum. RULE_EASE is the one value to tune: 1 puts
// its place on a cosine (stopping at each end, the fastest in the middle), 0 is the old steady speed, between
// them a mix of the two.
const RULE_EASE=1;
// 12-08 (the person: "아.. scanner는 과도하게 은은해서 사람눈에 도는게 보이지도 않는데 좀 고쳐야겠네"; the person picked 안 1, "마루를 또렷하게"): the wave's
// trough keeps the still frame's gray itself (WAVE_FLOOR 0: never lit off it) and only the crest shows, narrower and
// brighter now (WAVE_PEAK 3), passing round once every WAVE_LAP frames (40 = 4 s).
// `scanners`: a wide wave flows round the frame clockwise, no edge anywhere: WAVE_COUNT waves share
// the frame (fewer where one would be narrower than WAVE_MIN cells), one place rises and falls once
// every WAVE_LAP frames (40 = 4 s), in WAVE_STEPS shades in 24-bit color (the face's four in 256
// colors; fewer on a narrow wave, so two neighbouring cells never differ by more than one), its
// trough at the still frame's gray (WAVE_FLOOR 0: never lit off it) and its crest the brightest
// (never out), sharpened by WAVE_PEAK. In 256 colors the trough is the face's own frame gray and
// the crest alone climbs the ramp: the same shape as 24-bit, a bright blob over a gray border.
const WAVE_COUNT=3,WAVE_LAP=40,WAVE_STEPS=10,WAVE_PEAK=3,WAVE_FLOOR=0,WAVE_MIN=24;
// `border` (#1639): one bright arc, BORDER_ARC of the frame long, round once every BORDER_LAP frames.
const BORDER_ARC=1/4,BORDER_LAP=60;
// 11-16 (panel polish 1116, the person on v4.40.0: "점멸은 안하는데"): what waits for the person's answer blinks
// on Fleet's own beat (render_cells `_blink_phase`): WAIT_BLINK spinner frames (10 = 1 s, the clock's even
// second) in the lit red of `FACES.*.waitBlink`, as many in its other red.
const WAIT_BLINK=10;
// 11-16 (the person: "최대 5개 정도로 늘리고, 그전에 원래 형식으로 돌려"): MESSAGES shows the newest MESSAGES_MAX
// messages at most, each its head row and its first line (spec rule 31). 11-20 (the person: "대신 MESSAGE도 최대 3개 정도로
// 다시 줄이고"): three at most. 12-02 (the person: "요청에서 메시지도 마찬가지 맥락으로"): five in the requests tab, each on up to two rows.
const MESSAGES_MAX=3,MESSAGES_TAB=5;
// 11-20 (the person: "REPO에 엮어서 구분을 하나 더 두는게 맞을듯" / "REPO ---- SESSION ----"): the panel beside the native area has two groups: REPO
// (the repository's: its row, GIT, PEERS) and SESSION (this session's: MODEL, CTX, TITLE, NOW, QUESTIONS, the route box, MESSAGES, MEM; 11-27: CTX ends MODEL's row). Each group's head
// is one row `REPO ────` / `SESSION ────`. REPO's head is the REPO row itself (`REPO hearting · wt 12 ────`, no row more). SESSION's head stands
// where the empty row between the two groups' metadata stood, so it costs no row either, and goes with it short of rows. The bottom layout has no group
// heads: first row, GIT, PEERS, then the title and NOW row and the route box.
// 11-22 (the person, on the three drafts of the panel's tidy-up: "두칸이 아니라 한칸만 띄우도록 하자 그러면"): the line forms are one table (`core/references/session-shell.md`, *Two groups*). A group
// head is its bold name, its value and a rule, no indent (REPO, SESSION). The rows under it stand one cell in (GIT, PEERS, STATUS, BACKLOG; MODEL, CTX, TITLE, NOW), the items of STATUS and BACKLOG two. An activity
// is a rounded box with its `›` at the right end of its top line (QUESTIONS, ROUTE). The sections at the bottom are their name and a `›` at the right end, no rule, their items one cell in, a message's second row two.
// Every row a press opens ends in that one `›`. (12-18: the `›` marks are gone everywhere --
// the presses stay; what a press opens is told by the button shape and the row itself.)
// The line between CTX and TITLE is gone; `rule motion`'s light runs over the SESSION head's rule alone. Short of rows the SESSION head takes MODEL's value
// and row (`SESSION Opus 5.5 xhigh ───`), so the rows give way in the order and at the heights they did. What a row shows is cut by the old rule in the cells the indent leaves.
// 11-26 (panel B, the person's pick; `core/references/session-shell.md`, *Two groups*): beside the native area the REPO group is the one REPO row
// (`REPO   trial (main ↑2 ↓5)  wt 12`, the Git words in parentheses; no GIT row), PEERS, `STATUS 5 ›` alone and the BACKLOG head with the items the backend
// chose; the SESSION head is one rule without a word; one still rule stands over RESOURCES (over USAGE where the equipment is folded); a message is
// one row with its time at the right end. The rows are still allotted by the forms before B (`heldRows`), so nothing else moves (the pool, below).
// 11-16 (the person: "메모리도 메시지랑 같은 맥락이야"): MEM shows the newest MEM_MAX records at most, each its
// dim head row and its headline on up to two rows (spec rule 46 (b)). 11-18 (the person: "MEM는 최대 최근 3개만 띄워도 되겠다"): three at most.
// 12-02 (records tab; the person: "기록에 MEM, Backlog 같은거는 좀 5줄 정도"): MEM and the BACKLOG items five at most again.
const MEM_MAX=5,BACKLOG_MAX=5;
// 11-27 (MEM's kinds, "세 무리"): the backend's group of a record's kind (`session_panel.memory_group`) as the style its kind word takes: a work-style
// preference the request zone's teal, another kind a worker's guidance may come from the dispatch zone's violet, the rest dim as before.
const MEM_GROUP_KEYS={work:'zone_request',guide:'zone_dispatch'};
const memGroupKey=group=>Object.prototype.hasOwnProperty.call(MEM_GROUP_KEYS,group)?MEM_GROUP_KEYS[group]:'';
const defaults={layout:'side',side_width:40,side_min_columns:100,narrow:'bottom',auxiliary:'summary',bottom_rows:14,
  position:'right',theme:'terminal',shade:'none',route_line:'time',worker_box:'closed',rule_motion:'rule'};
// Panel color schemes (spec rule 22: the reviewed set A, the question rose one
// step deeper). `terminal` is the terminal's own background with the shared
// palette; `light` declares a light terminal; `mono` drops hue and keeps weight,
// glyphs and words. Text and glyphs always carry the state, so no scheme makes
// color the only signal. A face is the background the panel stands on: `light`
// for the light theme, else the terminal's background when it is known
// (COLORFGBG or the terminal's own reply to a native's query; nothing is asked).
const FACES={
  dark:{light:234,medium:235,body:253,secondary:248,title:246,frame:244,route:245,messages:242,accent:174,
    working:150,idle:186,blocked:174,dead:210,done:150,steward:[219,132],
    // 12-29 (the drawn look): a goal that stands still: its days in amber, its words a step under the body's white.
    still:179,quiet:250,
    // Spec rule 47: the moving frame's tones (the values at the top). The running frame's shades,
    // brightest first (the session spinner's vanilla, the running frame's color) down to the one
    // beside the neutral frame gray (`border`'s arc, `rule`'s lit frame; 12-08 the `scanners` wave
    // keeps the gray itself in its trough and climbs these steps only at its crest); the wave's two
    // ends in 24-bit color (the still frame's gray, the brightest); the head
    // rule's light, dimmest first (11-16, the person: "너무 과하게 은은해서 보이지도 않음": no longer the lit
    // frame's own vanilla, whose khaki steps sank beside it, but the gray ramp from the still rule's gray up
    // to a head a step brighter than the body text, in even steps); a waiting frame's reds, brightest first
    // (the frame's waiting red), in 256 colors, and its two ends in 24-bit color.
    orbit:[230,187,144,101],waveRGB:[[128,128,128],[255,255,215]],scan:[243,246,249,252,255],
    breath:[217,210,174],breathRGB:[[255,175,175],[215,135,135]],
    // 11-15 (panel polish 3): while a popup stands, everything outside it reads in `veil` alone.
    veil:239,
    // 11-15 (the person: "팝업이 여전히 구분이 잘 안되는데? 배경 컬러도 다르고 팝업은 폰트가 좀 더 밝아야"):
    // a popup's frame stands on `popup` (a step or two off the terminal's own background; one cell past
    // its side lines too), its line in `popupLine`, its words in `bright`, and a word drawn dim or gray
    // never reads below `popupFloor`. ("질문 선지 선택 효과를 틴트로 해 명확하게"): the choice the
    // question popup has chosen stands on `chosen` across the popup's inside, one ground and no other.
    // 12-16 (the person: "팝업의 배경 컬러가 지금와서 보니까 좀 눈이 아프긴해. 좀 더 원래 세션의 컬러에 맞춰줘."; of three drawn
    // designs, "③ 지금 흙색을 절반쯤 당김"): the popup keeps 11-17's earth tones, pulled about half way toward the
    // session's ground, with a softer brown-gray line and chosen row. The whole look is these values: `popup` the
    // ground, `popupLine` the frame's line, `popupTitle` the title, `chosen` the chosen row's ground, each a
    // 256-color step, `rgb` the same four in 24-bit color where the terminal says it takes it, and `popupOn` the
    // ground, line and chosen row taken from a ground whose color is known (OpenCode's painted one): [toward which
    // color, by what share]. A terminal's own color is not known (only dark or light), so Claude and Codex windows
    // stand on the fixed values. Another design is a change of these values (`popup` null is the terminal's own ground).
    bright:255,popup:234,popupLine:241,popupTitle:255,popupFloor:247,chosen:237,
    rgb:{popup:'#1f1b19',popupLine:'#75685f',popupTitle:'#ede6df',chosen:'#42322a'},
    popupOn:{popup:['#29221e',0.5],popupLine:['#b09a86',0.55],chosen:['#8a5a30',0.45]},
    // 11-15 (the person: "대기 중인건 점멸을 시키자" / "질문만"): what waits for the person's answer (the
    // question's red letters in QUESTIONS, `◑답 대기 N` on the folded strip) goes between these two reds,
    // the lit one first, on Fleet's one-second beat (WAIT_BLINK). 11-16 ("점멸은 안하는데"): 174 and 131 were
    // an L* gap of 15 apart; these are 34 apart (L* 79 and 44.5), the darker still readable.
    waitBlink:[217,95],
    // 11-16 (the person: "usage에서 하네스 이름도 어둡게 원래 테마 컬러를 넣어주고"): the harness names of the USAGE rows, each in
    // its Fleet hue (`hb_*`: Claude orange 209, Codex lavender 147, OpenCode sky 153) one step down, so a name reads
    // as a label and never louder than its numbers. Claude's 166 is about 15 L* below 209.
    harnessName:{claude:166,codex:104,opencode:110},
    // 12-22 (the person: "Idle 상태일때 완전한 회색이아니라 원래 컬러를 어둡게"; of three drawn steps, "2단계로"): the frame of an idle session is its
    // harness's running color (209, 147, 153) taken down to L* 44, about 10 under the neutral frame gray, so the hue stays and the frame
    // recedes from a running one. `rest` is the 256-color step picked by hand to keep the three hues apart, `restRGB` the 24-bit color.
    rest:{claude:130,codex:61,opencode:24},restRGB:{claude:'#9e543b',codex:'#646491',opencode:'#566a7e'},
    // 11-18 (the person: "패널 스캐너 동작도"): while a session works, the moving frame and the head rule's light take the
    // session's harness color instead of the vanilla ramp: the same steps (the arc's four, the head rule's five, the wave's two
    // ends), each a step of that harness's hue (`orbit` brightest first: a lit tint of the harness color, the color, two steps
    // toward the still frame's gray; `scan` the head rule's, dimmest first, from the still frame's gray to the lit tint, each step 8 or more L* above the one before and the last as bright as the body text; `waveRGB` the same two
    // ends in 24-bit color: the still frame's gray and the lit tint's own RGB). A waiting frame's reds, the unknown harness's
    // vanilla and mono are as before.
    ramp:{claude:{orbit:[216,209,137,102],scan:[243,137,209,216,223],waveRGB:[[128,128,128],[255,175,135]]},
      codex:{orbit:[189,147,104,245],scan:[243,104,177,183,189],waveRGB:[[128,128,128],[215,215,255]]},
      opencode:{orbit:[195,153,110,246],scan:[243,103,74,117,195],waveRGB:[[128,128,128],[215,255,255]]}}},
  light:{light:255,medium:254,body:237,secondary:241,title:241,frame:243,route:243,messages:245,accent:131,
    working:22,idle:58,blocked:131,dead:88,done:22,steward:[132,175],still:130,quiet:241,
    orbit:[22,65,108,151],waveRGB:[[118,118,118],[0,95,0]],scan:[244,242,240,238,236],
    breath:[88,124,131],breathRGB:[[135,0,0],[175,95,95]],
    veil:250,bright:232,popup:255,popupLine:137,popupTitle:232,popupFloor:241,chosen:223,waitBlink:[88,167],
    rgb:{popup:'#f8f3ee',popupLine:'#9c8571',popupTitle:'#342a23',chosen:'#ffe4cf'},
    popupOn:{popup:['#f1e7dc',0.5],popupLine:['#9c8571',0.9],chosen:['#fecca4',0.5]},
    // (The light face: the deep hues 166, 25, 31 (L* 54.7, 40, 52.3). Codex's name is the step lighter, 68 (L* 56.7); Claude's deep orange
    // and OpenCode's deep sky have more contrast on white than their base hues, so their names are the head's own deep hue.)
    harnessName:{claude:166,codex:68,opencode:31},
    // (On white a darker line would read stronger than a running one, so the idle frame recedes toward the ground instead: L* 60.)
    rest:{claude:137,codex:104,opencode:67},restRGB:{claude:'#c3806a',codex:'#7591c9',opencode:'#6897ae'},
    // 11-18 (PEERS: this window's number is its deep hue bold, every other window's one step back, "나머지는 컬러도 조금 어둡게"):
    // on white the step back is the lighter one. Claude uses base orange 209 here and deep 166 for its own number. Codex 68 (its name's own,
    // 16.8 from 25), OpenCode 66 (4.0 on white, 14.3 from 31, 23.5 from Codex's 68). Only PEERS reads it; the USAGE names keep `harnessName`.
    peerOther:{claude:209,codex:68,opencode:66},
    // (The light face's ramps, the deep pairs 166, 25, 31 first, toward the light ground: the harness's own steps; `scan` dimmest first,
    // from the still frame's gray up to the deep color.)
    ramp:{claude:{orbit:[166,209,216,223],scan:[243,102,137,209,166],waveRGB:[[118,118,118],[215,95,0]]},
      codex:{orbit:[25,68,146,189],scan:[243,60,61,26,25],waveRGB:[[118,118,118],[0,95,175]]},
      opencode:{orbit:[31,74,110,152],scan:[243,102,67,32,31],waveRGB:[[118,118,118],[0,135,175]]}}},
};
// Fleet's 256-color hues on each face. The light face takes the reviewed deep
// counterparts (running 22, attention 58, failure 88, project 23, model 60)
// instead of the earlier strong substitutes; the dark face changes only the
// failure red, and only on a shade.
// 11-18 (OpenCode's sky 153 -> 31, #0087af, 4.1 on white; Codex's 147 shares Sonnet's, so its deep pair is 25: the person chose the same color.)
// Claude's base orange 209 takes deep orange 166 (#d75f00) for text on a light face; direct and lab keep their own deep 130.
// 11-18: the three zone hues (orange, violet, aqua) and the five field hues (code blue, lab amber, design rose, docs sand,
// research sky) take their dark counterparts on the light face: the same hue at a contrast of 4.5 or more on white
// (130 4.7, 55 10, 29 4.5; 26 5.8, 130 4.7, 162 5.0, 94 5.7, 24 7.0), set apart from each other and the state hues
// (Lab distance 20 or more; lab 130 and docs 94 are the closest pair, as amber and sand are in the dark set).
const HUES={dark:{217:210},light:{253:237,252:238,150:22,186:58,217:88,116:23,209:166,176:60,147:25,153:31,230:22,219:132,137:94,
  208:130,99:55,43:29,69:26,214:130,205:162,180:94,38:24}};
const LINES=new Set(['frame','route','messages']);
function face(theme,background){return theme==='light'?'light':background==='light'||background==='dark'?background:'';}
// The ground a native painted itself (host.cjs samples its screen cells):
// panel/strip cells that would otherwise keep the terminal's own background
// stand on it, and shade/veil steps derive from it instead of the face's
// fixed steps, and a popup's ground is taken from it (`popupFace`). A shade steps the sampled
// color darker ('light' shade) or lighter ('medium'); the veil lifts a dark
// ground (or lowers a light one) so what stands behind a popup still dims.
function groundRgb(color){const m=/^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(String(color||''));return m?m.slice(1).map(x=>parseInt(x,16)):null;}
function to256(rgb){
  let best=16,bd=Infinity;const steps=[0,95,135,175,215,255];
  for(let n=16;n<256;n++){
    const c=n>=232?[8+10*(n-232),8+10*(n-232),8+10*(n-232)]:[steps[Math.floor((n-16)/36)],steps[Math.floor((n-16)/6)%6],steps[(n-16)%6]];
    const d=(c[0]-rgb[0])**2+(c[1]-rgb[1])**2+(c[2]-rgb[2])**2;
    if(d<bd){bd=d;best=n;}}
  return best;
}
function groundTone(color,key,colors){
  const rgb=groundRgb(color);if(!rgb)return undefined;
  const lum=0.299*rgb[0]+0.587*rgb[1]+0.114*rgb[2];
  const scale=key==='light'?0.9:key==='medium'?1.1:key==='veil'?(lum>=128?0.82:1.65):1;
  const scaled=rgb.map(v=>Math.max(0,Math.min(255,Math.round(v*scale))));
  return colors>256?'#'+scaled.map(v=>v.toString(16).padStart(2,'0')).join(''):to256(scaled);
}
// A moving frame cell's color: an arc or lit-frame shade from its face's ramp (0 the brightest); a wave
// at `level` (0..1) between its face's two ends in 24-bit color, else on its ramp (the dimmest first);
// the head rule's light step (1 the dimmest .. 5); a waiting step from its face's 256-color reds, or in
// 24-bit color (when the terminal says it takes it) a point on the cosine between its face's two ends.
const mix=(a,b,f)=>'#'+a.map((c,i)=>Math.round(c+(b[i]-c)*f).toString(16).padStart(2,'0')).join('');
function orbitTone(part,F,colors,harness=''){
  // A working session's tones are its harness's (`F.ramp`); a waiting one's reds (`breath`) and an unknown harness's are the face's own.
  const R=part.tone!=='breath'&&F.ramp&&F.ramp[harness]||F;
  if(part.tone==='arc')return R.orbit[Math.max(0,Math.min(R.orbit.length-1,part.level))];
  if(part.tone==='scan')return R.scan[Math.max(0,Math.min(R.scan.length-1,part.level-1))];
  if(part.tone==='wave'){const [lo,hi]=R.waveRGB,q=Math.max(0,Math.min(1,part.level));
    // 12-08: in 24-bit the trough (0) is the still frame's gray itself; in 256 colors it is the
    // face's frame gray (the same step), and the crest alone climbs the ramp.
    return colors>256?mix(lo,hi,WAVE_FLOOR+(1-WAVE_FLOOR)*q):q>0?R.orbit[Math.round((1-q)*(R.orbit.length-1))]:F.frame;}
  const steps=part.steps,k=part.step;
  if(colors>256&&steps>1){
    const f=(Math.cos(Math.PI*k/(steps-1))+1)/2,[hi,lo]=F.breathRGB;
    return mix(lo,hi,f);
  }
  return F.breath[Math.max(0,Math.min(F.breath.length-1,k))];
}
// An idle session's frame color on a face, for its harness (undefined for a harness the face has no color for).
const restTone=(F,harness,colors)=>colors>256&&F.restRGB&&F.restRGB[harness]!==undefined?F.restRGB[harness]:F.rest?F.rest[harness]:undefined;
function appearance(rows,configuration={},{colors=256,noColor=false,background='',harness='',ground=''}={}){
  const cfg={...defaults,...configuration},theme=['terminal','light','mono'].includes(cfg.theme)?cfg.theme:'terminal';
  if(noColor)return rows;
  const known=face(theme,background),full=colors>=256;
  // A shade needs a known face: on an unknown background the panel keeps the terminal's own.
  const shade=['light','medium'].includes(cfg.shade)&&full&&known?cfg.shade:'';
  const F=FACES[known||'dark'];
  return rows.map(row=>row.map(part=>{
    let foreground=Number.isInteger(part.foreground)&&part.foreground>=0||/^#[0-9a-f]{6}$/i.test(String(part.foreground))?part.foreground:null,dim=part.dim===true,bold=part.bold===true;
    // Spec rule 25: a frame or route box in a state color reads as the plain line where no hue is shown.
    const role=theme==='mono'&&part.role==='frame-state'?'frame':theme==='mono'&&part.role==='route-dead'?'route':part.role||'';
    // Spec rule 25: an idle session's frame (`rest`: its harness) takes that harness's color one step back, on its face (an unknown
    // face the dark face's). Mono, `NO_COLOR` and fewer than 256 colors keep the neutral line.
    const rest=role==='frame'&&part.rest&&theme!=='mono'&&full?restTone(FACES[known||'dark'],part.rest,colors):undefined;
    // (Box lines never turn bold: weight changes a line's stroke and, in some terminals, its width.)
    if(role==='route-dead')bold=false;
    // Spec rule 50 (d): Git's `↑N`/`↓N` keep Fleet's green and red only where the panel shows
    // hue; in mono and eight colors they read as the rest of the Git words, dim.
    if(role==='git-fresh'&&(theme==='mono'||!full)){foreground=null;bold=false;dim=true;}
    if(theme==='mono'&&part.code===true)part={...part,underline:true};
    if(!full){
      // Eight colors: the light theme leaves the pale default white to the terminal.
      if(theme==='mono')foreground=null;
      else if(theme==='light'&&foreground===7)foreground=null;
      return {...part,foreground,bold,...(role==='git-fresh'?{dim}:{})};
    }
    if(theme==='mono')foreground=null;
    else if(foreground!==null&&(known==='light'||shade))foreground=HUES[known||'dark'][foreground]??foreground;
    // The question's border, `◑` and `›` are rose; mono keeps them by weight.
    // (Box lines never turn bold: weight changes a line's stroke and, in some terminals, its width.)
    if(role==='accent'||role==='accent-line'){if(theme!=='mono')foreground=Number.isInteger(part.blinkTone)?F.waitBlink[part.blinkTone]??F.accent:F.accent;else if(role==='accent')bold=true;dim=false;}
    // A state glyph takes its face's state color, at full strength.
    else if(role.startsWith('state:')&&theme!=='mono'&&(shade||known==='light')&&F[role.slice(6)]){foreground=F[role.slice(6)];dim=false;}
    // The session's own state keeps Fleet's session keys (running g_spin, idle
    // g_work_off, waiting g_blocked) on every face; the state colors above are
    // the route and stage marks' (running 150 / idle 186).
    else if(role==='session'&&theme!=='mono'&&(shade||known==='light'))dim=false;
    // Spec rule 25: a running or waiting session's frame keeps its state word's color
    // (Fleet's session key, the light face's deep counterpart) at full strength.
    else if(role==='frame-state')dim=false;
    // A failed route's box line: its face's failure color, at full strength.
    // (On the dark face without a shade that is the glyph's and word's own red, Fleet's g_dead:
    // 11-15 design F 9.)
    else if(role==='route-dead'){if(known&&(shade||known==='light'))foreground=F.dead;dim=false;}
    // The steward mark's two beats on a known face: Fleet's pink, then a receding pink
    // (no dim on top, so a shade keeps the hue); the light face takes the deep pair.
    // The steward's number does not blink (spec rule 35 (a)): it keeps the lit pink.
    else if(role==='steward'&&theme!=='mono'&&known){foreground=F.steward[part.beat===true&&!bold?1:0];dim=false;}
    else if(role==='steward'&&theme==='mono')dim=false;
    else if((role==='goal-still'||role==='goal-words')&&theme!=='mono'){foreground=role==='goal-still'?F.still:F.quiet;dim=false;}
    // Spec rule 47: the moving frame's cells take their step's tone on their face (an unknown face
    // the dark face's), at full strength; mono never moves (no tone).
    else if(role==='harness-name'&&theme!=='mono'){foreground=((part.peer&&F.peerOther)||F.harnessName)[part.harness]??foreground;dim=false;}
    else if(role==='orbit'&&theme!=='mono'&&part.tone){foreground=orbitTone(part,FACES[known||'dark'],colors,harness);dim=false;}
    // Spec rule 22: on a known face each line takes its role's color with or
    // without a shade (frame 244/243, route 245/243, messages 242/245); an
    // unknown face keeps the terminal's own, mono keeps no hue.
    else if(rest!==undefined){foreground=rest;dim=false;}
    else if(LINES.has(role)&&known&&theme!=='mono'){foreground=F[role];dim=false;}
    // 12-18: a button's tint is the popup chosen row's ground (the one named value, `chosen` in
    // each face) wherever hue can be shown; mono, NO_COLOR and eight colors draw the bracketed
    // word instead (the press shape is the word in render, and no background is set here).
    const buttonBg=role==='button'&&theme!=='mono'?popupTone(F,'chosen',colors):undefined;
    if(shade){
      // On a shade nothing is dimmed on top: secondary text and lines take their own color.
      if(rest!==undefined){/* kept as it is */}
      else if(LINES.has(role)){foreground=F[role];dim=false;}
      else if(role==='title'){foreground=F.title;dim=false;}
      // A kind word's bracket keeps its field's hue and its weight step (quick dim) on a shade too, as a zone rule's line does
      // its zone's (11-27).
      else if((role==='kind'||role==='zone-rule')&&foreground!==null){/* kept as it is */}
      else if(foreground===null||dim||role==='secondary'){foreground=foreground===null&&!dim&&role!=='secondary'?F.body:F.secondary;dim=false;}
      const gt=ground?groundTone(ground,shade,colors):undefined;
      return {...part,foreground,dim,bold,background:buttonBg!==undefined?buttonBg:gt!==undefined?gt:F[shade]};
    }
    // A declared light terminal: secondary text takes its color instead of a dim default.
    if(theme==='light'&&foreground===null&&dim){foreground=F.secondary;dim=false;}
    const done={...part,foreground,dim,bold};
    // Cells with no ground of their own stand on the native's painted ground
    // where the host sampled one (opencode); everywhere else they keep the
    // terminal's own, exactly as before.
    if(ground&&done.background===undefined){const gt=groundTone(ground,'ground',colors);if(gt!==undefined)done.background=gt;}
    if(buttonBg!==undefined)done.background=buttonBg;
    return done;
  }));
}
// A combining mark or joined emoji stays with the character it belongs to.
const SEGMENTER=typeof Intl==='object'&&Intl.Segmenter?new Intl.Segmenter(undefined,{granularity:'grapheme'}):null;
const JOINS=/[\p{M}\u200d\u1160-\u11ff\u{1f1e6}-\u{1f1ff}\u{1f3fb}-\u{1f3ff}]/u;
const graphemes=s=>SEGMENTER&&JOINS.test(s)?Array.from(SEGMENTER.segment(s),x=>x.segment):[...s];
// Spec rule 49 (d): the narrow-width judgment is one constant (native-display's NATIVE_MIN), so
// the editor has no `threshold`; `side_min_columns` stays in `defaults` only so a saved policy
// keeps its keys.
const fields=['layout','position','side_width','narrow','auxiliary','bottom_rows','theme','shade','route_line','worker_box','rule_motion',
  'allocation_strategy','allocation_window','allocation_gate','allocation_exponent','allocation_owner_pref','allocation_worker_pref',
  'allocation_pref_weight','allocation_share_claude','allocation_share_codex','allocation_share_opencode','steward_interval','steward_max'];
const OPTIONS={layout:['side','bottom'],position:['right','left'],narrow:['bottom','compact'],auxiliary:['summary','detail'],
  theme:['terminal','light','mono'],shade:['none','light','medium'],route_line:['time','model'],worker_box:['closed','open','none'],rule_motion:['rule','border','scanners','off'],
  allocation_strategy:['capacity-aware','balanced','least-recent-attempts'],
  allocation_owner_pref:['claude','codex','opencode','none'],allocation_worker_pref:['claude','codex','opencode','none'],
  allocation_pref_weight:[0.5,0.65,0.85,1],allocation_share_claude:[0.2,0.3,0.5,0.7,1],
  allocation_share_codex:[0.2,0.3,0.5,0.7,1],allocation_share_opencode:[0.2,0.3,0.5,0.7,1]};
// Shipped allocation/steward values (profiles/dispatch-defaults.yaml).
const fleetDefaults={allocation_strategy:'balanced',allocation_window:30,allocation_gate:85,
  allocation_exponent:2,allocation_owner_pref:'claude',allocation_worker_pref:'codex',
  allocation_pref_weight:0.85,allocation_share_claude:0.5,allocation_share_codex:1,allocation_share_opencode:0.3,
  steward_interval:7200,steward_max:2};
// The session's own state, as Fleet's session row judges and draws it
// (render_cells `_LIVE_GLYPH`/`_state_key`): a working session spins.
const SPIN='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏';
// Spec rule 26: an answer being typed in for the person reads as running. Spec rule 29:
// the state is told by glyph and color alone (no `running`/`idle`/`waiting` word); the
// three glyphs differ in shape, so mono and NO_COLOR still tell them apart.
const LIVE={working:['spin','g_spin'],submitting:['spin','g_spin'],idle:['●','g_work_off'],blocked:['◑','g_blocked']};
// Spec rule 47 (11-14: the outer frame; 11-15 panel polish 4: the setting picks the frame's or the
// rule's motion, the values at the top), every value of the moving frame in one place. Waiting,
// whatever the setting (but `off`), the whole frame breathes red once every BORDER_BREATHE frames
// (48 = 4.8 s) through BORDER_BREATHE_STEPS shades on a cosine (24-bit color; BORDER_BREATHE_STEPS_256
// in 256 colors), each shade an equal time; the head rule stays the plain thin `─` then (spec rule 52).
const BORDER_SHADES=4,BORDER_BREATHE=48,BORDER_BREATHE_STEPS=6,BORDER_BREATHE_STEPS_256=3;
const mod=(t,n)=>((Math.trunc(t)%n)+n)%n;
// A breath's shade at a frame: 0 brightest .. steps-1 darkest, down and back up, each shade for an
// equal stretch of the breath (2 (steps-1) stretches).
function breathStep(tick,steps){
  const slots=2*(steps-1),s=Math.floor(mod(tick,BORDER_BREATHE)*slots/BORDER_BREATHE);
  return s<steps?s:slots-s;
}
// 11-16: the waiting blink on Fleet's beat, from the clock (the spinner frame), not from when a state began:
// lit (`FACES.*.waitBlink[0]`) through the even second, the other red through the odd one; and the next
// frame it changes at.
function blinkTone(tick){return mod(Math.floor(Math.trunc(tick)/WAIT_BLINK),2)===0?0:1;}
function blinkNext(tick){return (Math.floor(Math.trunc(tick)/WAIT_BLINK)+1)*WAIT_BLINK;}
// The cells of the parts marked `blink` in rows of parts (row, column, glyph, the part): one per glyph,
// spaces and a glyph a zero-width mark joins left out (the host swaps one cell at a time).
function blinkCells(rows,measure,clean,first=0,last=rows.length){
  const cells=[];
  for(let y=first;y<last;y++){let x=0;
    for(const part of rows[y]||[]){
      for(const c of clean(part.text)){const w=measure(c);
        if(!w){if(cells.at(-1)?.row===y&&cells.at(-1).col+cells.at(-1).w===x)cells.pop();continue;}
        if(part.blink&&c.trim())cells.push({row:y,col:x,ch:c,w,blink:part});
        x+=w;}
    }
  }
  return cells.map(({w,...c})=>c);
}
// `border`: where the arc's head stands at a frame on a frame of `cells` cells, from `start`, and its
// shade at a cell `behind` cells back from its head (0 the head .. BORDER_SHADES-1), or -1 past its tail.
function orbitHead(tick,cells,start){return mod(start+Math.floor(Math.trunc(tick)*cells/BORDER_LAP),cells);}
function orbitShade(behind,length){return behind<length?Math.min(BORDER_SHADES-1,Math.floor(behind*BORDER_SHADES/length)):-1;}
// `scanners`: how many waves a frame of `cells` cells carries, the shades a wave of that width keeps
// (one shade at most between neighbouring cells: the brightness climbs at most WAVE_PEAK·π/width a
// cell), and a cell's level (0..1, in those shades) at a frame:
// (½ + ½ cos 2π(place/cells · waves − frame/WAVE_LAP))^WAVE_PEAK.
function waves(cells){return Math.max(1,Math.min(WAVE_COUNT,Math.floor(cells/WAVE_MIN)));}
function waveSteps(cells,most){return Math.max(1,Math.min(most,Math.floor(cells/waves(cells)/(WAVE_PEAK*Math.PI))));}
function waveLevel(at,tick,cells,steps){
  // The lap is the period: the tick first drops its whole laps, so a frame `WAVE_LAP` on paints the same
  // double as that frame (a cell on a rounding edge reads the same shade both times).
  const t=Math.trunc(tick)%WAVE_LAP;
  const u=.5+.5*Math.cos(2*Math.PI*(at/cells*waves(cells)-t/WAVE_LAP));
  return Math.round(Math.pow(u,WAVE_PEAK)*steps)/steps;
}
// `rule`: the light over an `n`-cell head rule: where its middle stands at a frame (null while the
// dark rule rests), its shade at cell `i` (5 the brightest, 0 none), and the next frame it looks
// different at (the next frame while the light is inside; its return at the end of the rest).
const RULE_CYCLE=RULE_SCAN+RULE_REST-1;
function scanAt(tick,n){
  const plateau=(RULE_PEAK-1)/2,lo=-(RULE_FADE+plateau)-1,hi=n+RULE_FADE+plateau,q=mod(tick,RULE_CYCLE);
  if(q>=RULE_SCAN)return null;
  // (The middle stands on a whole cell, so the brightest run is always RULE_PEAK cells.)
  const steady=q<RULE_SCAN/2?q/(RULE_SCAN/2):2-q/(RULE_SCAN/2),swing=(1-Math.cos(2*Math.PI*q/RULE_SCAN))/2;
  const y=steady+RULE_EASE*(swing-steady);
  return Math.round(lo+y*(hi-lo));
}
function scanLevel(tick,i,n){
  const plateau=(RULE_PEAK-1)/2,c=scanAt(tick,n);
  return c===null?0:Math.max(0,RULE_FADE+1-Math.max(0,Math.abs(i-c)-plateau));
}
function scanNext(tick,n){
  const t=Math.trunc(tick),lit=f=>{const c=scanAt(f,n),reach=RULE_FADE+(RULE_PEAK-1)/2;return c!==null&&c+reach>=0&&c-reach<n;};
  if(lit(t))return t+1;
  for(let f=t+1;f<=t+RULE_CYCLE;f++)if(lit(f))return f;
  return t+1;
}
function change(value,key,step){
  const options=OPTIONS,present=value[key]??fleetDefaults[key];
  if(options[key]){let list=options[key];
    if(!list.includes(present))list=[...list,present].sort((a,b)=>typeof a==='number'&&typeof b==='number'?a-b:0);
    return {...value,[key]:list[(list.indexOf(present)+step+list.length)%list.length]};}
  const bounds={side_width:[32,80,1],bottom_rows:[8,20,1],side_min_columns:[80,1000,10],
    allocation_window:[3,300,1],allocation_gate:[0,100,1],allocation_exponent:[1,4,1],
    steward_interval:[600,86400,600],steward_max:[1,8,1]},[lo,hi,n]=bounds[key];
  return {...value,[key]:Math.max(lo,Math.min(hi,present+step*n))};
}
// 11-30: the route box's request zone shows this many requests at most (the rest fold to `+N`).
const REQUEST_KEEP=3;
// 12-08: the SHELL box shows this many commands at most (the rest count as `↓ N more`; the popup lists them all).
const SHELL_MAX=5;
// A request this session has to answer: a received one still open.
const owedRequest=q=>q.side==='in'&&(q.state==='open'||q.state==='partial');
// 12-01 (panel tabs; the person: "백로그 같은건 확실히 다른 탭으로 빼는게 좋긴하지", then "이 꼴로 진행" on the three tabs' pictures): beside
// the native area the middle of the panel is one of three tabs: `work` (the routes; 12-02: no request, each zone a box of its own, below),
// `requests` (12-16: the discussions' boxes, then every request in one box, `N REQUESTS`, then MESSAGES) and `records` (STATUS, BACKLOG and MEM under
// QUESTIONS; the head no longer lists them). The head (the session, REPO, PEERS, MODEL, the failure row, TITLE, NOW), the tab row,
// QUESTIONS, RESOURCES, USAGE and the last row stand in every tab. A tab is only what this one projection passes on before the rows are
// laid out, so one height ladder serves every tab. The window holds the tab (the host's, never saved, `work` in a new one); a press on a
// tab's name changes it, nothing else does. The bottom layout and the folded strip have no tabs.
const TABS=['work','requests','records'];
// The rows the frame leaves the middle at least (a shorter window gives the frame's own rows first).
const TAB_MIDDLE=8;
// 12-02 (the yield made light): the other tabs' answer to whether the frame's three rows let their middles stand larger (`render`), kept with
// all it was asked with but the beat's `frame`, which moves no row (colors and one-cell glyphs): a blink or a spinner's redraw asks no tab
// again; any other change asks afresh. Only this renderer keeps it (a window taken over asks again).
let yielded={};
// 12-08: the other tabs' empty rows, for the folded RESOURCES section's further rows (`resourceMore`), kept the same way.
let roomed={};
// 12-16 (the person: "세션간 토론은 꽤나 중요한 기능으로서 활용이 가능할것 같은데 … 패널에서도 독립된 형식으로 띄워여할것 같아", then the
// picked sketch): the discussions between sessions the backend words (`discussions`, `discussion_rows`), one box each at the top of the
// requests tab (`소통`, English `Talk`). A request row of a discussion (`discussion`: its box's id) stands in that box alone, never again in
// REQUESTS; elsewhere (the bottom layout, the folded strip) it stays the request row it was. (12-16: a record still open in a box that
// ended, a three-session discussion its opener ended with a new revision, is an ordinary request again: it stands in REQUESTS, as the
// tab's count to answer counts it.)
const discussionsOf=model=>(Array.isArray(model.discussions)?model.discussions:[]).filter(d=>d&&typeof d==='object'&&typeof d.id==='string'&&d.id);
// (12-22: a discussion that is a round of this session's topic, `topic`, stands in the work tab's box of that topic alone.)
const withoutDiscussions=(requests,discussions)=>{const boxed=new Set(discussions.map(d=>d.id)),ended=new Set(discussions.filter(d=>d.done===true).map(d=>d.id));
  return (Array.isArray(requests)?requests:[]).filter(q=>!(q&&typeof q==='object'&&typeof q.discussion==='string'&&(q.topic===true||boxed.has(q.discussion)
    &&!(ended.has(q.discussion)&&(q.state==='open'||q.state==='partial')))));};
// 12-16 (the person: "사용자와 직접 토론하는 라우팅도 있잖아? 그건 작업에 떠야할거고"): the direction checks of this session's framed routes
// the backend words (`directions`, `direction_rows`), one DISCUSSION box each at the top of the work tab. A route whose box is drawn is left
// out of the route rows (its `frame → ??` line would say the same thing twice); the route counts follow. A box short of rows does not stand,
// and its route keeps its line and its press as before (`directionBoxes`, below). Elsewhere (the bottom layout, the folded strip, the route
// popup) it stays the route it was.
// 12-22: a discussion with the person (`talk`: its record, `discussion_record.box`) is one of these boxes. It has no route; a press opens its record.
const directionsOf=model=>(Array.isArray(model.directions)?model.directions:[]).filter(d=>d&&typeof d==='object'&&(d.kind==='direction'||d.kind==='talk')&&typeof d.id==='string'&&d.id);
function withoutDirections(model,directions){
  const boxed=new Set(directions.map(d=>d.id)),routes=Array.isArray(model.routes)?model.routes:[];
  const counted=routes.slice(0,Math.max(0,model.route_count??routes.length)),gone=counted.filter(r=>r&&boxed.has(r.id)).length;
  if(!routes.some(r=>r&&boxed.has(r.id)))return {};
  const total=Number.isInteger(model.route_total)&&model.route_total>=counted.length?model.route_total-gone:counted.length-gone;
  const label=String(model.route_label||'');
  return {routes:routes.filter(r=>!(r&&boxed.has(r.id))),route_count:counted.length-gone,route_total:total,
    route_label:total>0?label.replace(/^route \d+/,'route '+total):''};
}
// 12-24 (the person: "GOAL별로 그 아래에 배치하는 구조로 가야하는 것 같아. 그러면 GOAL는 박스로 둘게 아니라 일종의 헤더의 역할을 해줘야하는거지", then of the
// two drawn, "2번 처럼 상자는 넣어야하고, 다만 헤더에 goal이라는 표시 정도는 앞에 달아야지"; then, on the screen itself, "그러면 SHELL은 일단 별도로 두고 라우팅만 GOAL아래에
// 두도록 개편하자. SHELL은 백로그로 두고"): the goals the backend words (`goals`, `goal_line.panel_goals`) are the work tab's headings: `mine`, this window's, each with
// the boxes of its own routes (and their direction checks) under it. A route names its heading
// (`goal`); one that names none stands under `GOAL 없음`. 12-25 (the person: "감독-피감독 체계로 일종의 '팀'을 꾸리는 경우 까지만 허락하는게 맞지 싶어"; of the
// drawn ones, "감독이 한 번 밝힌 때"): a goal is there in the window that set it and in the ones declared into its team (`team`), nowhere else. With no goal of its own the window has no heading. The discussion with the person stands over
// the headings, SHELL and SCHEDULED under them, one box each as ever.
const goalsOf=model=>{const g=model.goals&&typeof model.goals==='object'?model.goals:{};
  const list=v=>(Array.isArray(v)?v:[]).filter(x=>x&&typeof x==='object'&&typeof x.id==='string'&&x.id&&typeof x.end==='string'&&x.end.trim());
  return {mine:list(g.mine),still:list(g.still)};};
const anyGoal=goals=>goals.mine.length+goals.still.length>0;
// 12-29 (the person: "애초에 목표는 명시적으로 닫는게 아닌이상 닫으면 안되지"): the goals nobody moved for two days, the ones at rest and, for a day,
// the ended ones (`still`) stand under all of that, a row each. So a route's place: among the goals being worked on (`mine`), then the one
// after them for a route of no goal, then the still goals'.
const goalAt=(goals,item)=>{const id=item&&item.goal,at=goals.mine.findIndex(g=>g.id===id);return at>=0?at:goals.mine.length+1+goals.still.findIndex(g=>g.id===id);};
// The boxes over the routes in the order they are drawn: the discussion with the person, then each goal's direction checks.
const checkAt=(goals,d)=>d.kind==='direction'?goalAt(goals,d):-1;
const goalOrder=(goals,directions)=>anyGoal(goals)?directions.sort((a,b)=>checkAt(goals,a)-checkAt(goals,b)):directions;
// A still goal's row: `GOAL <its first words>…   5일째 멈춤  [74]`: where it stands and the number of the window that has it, each in a column at the
// right end of all of them; short of cells the number goes, then where it stands, before the words have less than six.
function stillGoalRow(goals,{text,measure,clean,t,cut,width}){
  const size=parts=>parts.reduce((n,p)=>n+measure(clean(p.text)),0),blank=n=>text(' '.repeat(Math.max(0,n)));
  const word=goal=>goal.state==='achieved'?text(clean(t('goal_achieved','✓ 이룸')),'lvl_g'):goal.state==='stopped'?text(clean(t('goal_stopped','그만둠')),'dim')
    :goal.state==='resting'?text(clean(t('goal_resting','{day}까지 쉼')).replace('{day}',clean(goal.day).slice(5)),'dim')
    :{...text(clean(t('goal_stalled','{n}일째 멈춤')).replace('{n}',String(goal.days??'?')),'lvl_y'),role:'goal-still'};
  const number=goal=>goal.own&&typeof goal.own==='object'&&clean(goal.own.tag).trim()?[{...text('['+clean(goal.own.tag).trim()+']',goal.own.key||'dim'),...(goal.own.me===true?{bold:true}:{})}]:[];
  const wordW=Math.max(0,...goals.map(g=>size([word(g)]))),numberW=Math.max(0,...goals.map(g=>size(number(g)))),room=width-5;
  // (`held`: what no box shows of the routes under it, as a heading says it)
  return (goal,held=[])=>{
    const state=[blank(wordW-size([word(goal)])),word(goal)],count=held.length?[...held,text(' ')]:[];
    const end=[[...count,...state,...(numberW?[text('  '),blank(numberW-size(number(goal))),...number(goal)]:[])],[...count,...state],count].find(parts=>room-size(parts)-1>=6)||[];
    const words=cut([{...text(clean(goal.end).trim(),'loc_repo'),role:'goal-words'}],Math.max(1,room-(end.length?size(end)+1:0)));
    return [text('GOAL','dim'),text(' '),...words,...(end.length?[blank(room-size(words)-size(end)),...end]:[])];
  };
}
function tabView(tab,model,on,boxes){
  if(!on)return {model,tabs:false,requestKeep:REQUEST_KEEP,foldAction:'popup:MESSAGES'};
  tab=TABS.includes(tab)?tab:'work';
  const owed=(Array.isArray(model.requests)?model.requests:[]).filter(q=>q&&typeof q==='object'&&owedRequest(q)).length;
  // 12-02 (the person: "작업도 개수를 옆에 적어도 될것 같고"): the work tab's count is the route box head's (`4 ROUTE`, or its label's `route 3`).
  const routes=Array.isArray(model.routes)?model.routes:[],counted=routes.slice(0,Math.max(0,model.route_count??routes.length)).length;
  const work=counted?(Number.isInteger(model.route_total)&&model.route_total>=counted?model.route_total:counted):+(/^route (\d+)/.exec(String(model.route_label||'').trim())||[0,0])[1];
  const base={...model,status_doc:undefined,backlog_doc:undefined,board_doc:undefined},noRoutes={routes:[],route_count:0,route_total:0,route_label:''};
  // 12-16: `⇄N` on the tab row, the discussions still open (an ended one's box stays a while; it is not counted).
  const discussions=discussionsOf(model),talking=discussions.filter(d=>d.done!==true).length;
  // (and `⇄N` after `작업` the direction checks still open, which wait for the person: every one, `directions_open`, whatever boxes stand.)
  const goals=goalsOf(model),directions=goalOrder(goals,directionsOf(model)),open=model.directions_open;
  const asking=Number.isInteger(open)&&open>=0?open:directions.filter(d=>d.done!==true).length;
  // (`boxes`: how many of the boxes the layout drew; the routes of the rest stand as route rows.)
  const boxed=Number.isInteger(boxes)?directions.slice(0,Math.max(0,boxes)):directions;
  const view={tabs:true,tab,owed,work,talking,asking,middle:TAB_MIDDLE};
  if(tab==='requests')return {...view,model:{...base,...noRoutes,memory_items:[],memory:[],requests:withoutDiscussions(model.requests,discussions)},
    requestKeep:Infinity,requestsBox:true,discussions};
  if(tab==='records')return {...view,model:{...base,...noRoutes,requests:[],messages:[]},records:{status:model.status_doc,backlog:model.backlog_doc,board:model.board_doc}};
  // 12-02 (the person: "그 request가 1개만 보일거면 굳이 여기에 왜 넣지..?", then "작업 탭에서 뺌"): the work tab shows no request; they
  // live in the requests tab, and the tab row's `요청 N` tells of the ones to answer.
  return {...view,model:{...base,requests:[],messages:[],memory_items:[],memory:[],...withoutDirections(base,boxed)},discussions:boxed,directions,goals};
}
function render({frame=0,since,width,height,side,fill=side,model={},native={},state,sid,brief,sent,sections,configuration,settings,routeScroll=0,focused=false,cwd='',harness='',cellWidth,background='',ground='',folded=false,resourcesOpen=false,tab='work',directionBoxes,tabGap=true},fromTab=false){
  if(settings)return require('./settings-popup.cjs').draw({width,height,settings,model,configuration,cellWidth,background,ground});
  // Spec rule 49 (c): a folded panel is the strip under the native area, in every placement.
  folded=folded===true;
  const unfiltered=model,view=tabView(tab,model,!!side&&!folded,directionBoxes);model=view.model;
  width=Math.max(folded?1:12,width);height=Math.max(folded?1:4,height);
  const cfg={...defaults,...configuration};
  const labels=model.labels||{},styles=model.styles||{},t=(k,f)=>labels[k]||f;
  const text=(value,key='dim')=>({text:String(value??''),...(styles[key]||{dim:key==='dim'})});
  // 12-18 (the person: "버튼 같아보이도록 뭔갈 해야할듯"; of the two drawn designs, (가) the tinted
  // button): the one button shape -- a word with one blank cell each side on the chosen tint
  // (``role:'button'``, painted in `appearance` from the faces' `chosen`) -- shared by the
  // finished-result ✕, the folded `+N` button and the STATUS · BACKLOG buttons. Where no hue
  // can be shown (mono, NO_COLOR, eight colors) the same word stands in brackets instead.
  const plainButton=cfg.theme==='mono'||model.no_color===true||(model.colors??256)<256;
  const buttonPart=(label,key='loc_repo')=>plainButton?text('['+label+']',key):{...text(' '+label+' ',key),role:'button'};
  const line=(value,key)=>[text(value,key)];
  const clean=s=>String(s??'').replace(/[\x00-\x1f\x7f-\x9f]/g,' ');
  const measure=cellWidth|| (s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0));
  function clip(parts,limit){let out=[],used=0;for(const part of parts){let s='';for(const c of clean(part.text)){const w=measure(c);if(used+w>limit)break;s+=c;used+=w;}if(s)out.push({...part,text:s});if(used>=limit)break;}return {parts:out,used};}
  let inner=width-4,routeArea=null,answerTarget='';const content=[],hits=[],edge=[];
  // 11-15: what waits for the person's answer blinks between two reds on Fleet's one-second beat (11-16; spec
  // rule 47's tick; not with `rule motion` off, mono, NO_COLOR, fewer than 256 colors or the settings).
  const waitBlinks=cfg.rule_motion!=='off'&&model.no_color!==true&&cfg.theme!=='mono'&&(model.colors??256)>=256;
  const blinking=part=>waitBlinks&&part.role==='accent'?{...part,blink:true}:part;
  // 11-15 (popup design A): the questions waiting here, as the editor sums them up (it reads each whole in the
  // popup): `count` boxes, `waits` (11-28: each waiting request's word, first line, `answerable` and `open`),
  // `answerable` (one of them is answered here, now).
  const summary=(()=>{if(typeof brief!=='function')return null;try{const b=brief();return b&&b.count>0?b:null;}catch{return null;}})();
  // `groups` names the statusline groups a row paints (head, git, context, wait, jobs, route, quota).
  const contentGroups=[];
  function add(parts,action,groups){const row=content.length;if(Array.isArray(action))for(const span of action)hits.push({row:row+1,left:2+span.left,right:2+span.right,action:span.action});else if(action)hits.push({row:row+1,left:2,right:width-3,action});content.push(parts);contentGroups.push(groups||[]);}
  // Spec rule 34 (a): a row breaks only between tokens. A token is a word (text with no
  // space in it, across parts too), a model name with its version (`Sonnet 5.5`,
  // `(Opus 5.5·xhigh)`), or a lone `·`/`›` with the word after it (`· failed`, `› test`).
  // A joined token wider than a row comes apart at its own spaces first.
  function units(parts){
    const out=[];let space=false;
    for(const part of parts)for(const token of clean(part.text).match(/\s+|\S+/gu)||[]){
      if(/^\s+$/.test(token)){space=true;continue;}
      const x={part,text:token,gap:space},last=out.at(-1),prev=last&&last.at(-1);space=false;
      if(prev&&(!x.gap||/^[·›]$/u.test(prev.text)||/^\d+(?:\.\d+)+/u.test(token)&&/[A-Za-z]$/u.test(prev.text)))last.push(x);
      else out.push([x]);
    }
    const sized=[];
    for(const unit of out){
      const size=unit.reduce((n,x,i)=>n+(i&&x.gap?1:0)+measure(x.text),0);
      if(unit.length>1&&size>inner)for(const x of unit)sized.push({tokens:[x],size:measure(x.text),gap:x.gap});
      else sized.push({tokens:unit,size,gap:unit[0].gap});
    }
    return sized;
  }
  function wrap(parts,maximum=3,action,into){
    // `into` collects the rows for a caller that places them after measuring.
    const put=into?row=>into.push(row):row=>add(row,action);
    // Unbounded rows (a kept message body) carry a token wider than a row on to
    // the next rows by character cells; bounded rows keep their one-row `…`.
    const keep=maximum===Infinity;
    let current=[],used=0,count=0;
    for(const {tokens,size,gap:before} of units(parts)){
      const gap=before&&used?1:0,first=tokens[0];
      if(keep&&size>inner){
        if(gap&&used+1<inner){current.push({...first.part,text:' '});used++;}
        else if(gap){put(current);current=[];used=0;}
        let s='';
        for(const g of graphemes(first.text)){
          const w=measure(g);
          if(used&&used+w>inner){if(s)current.push({...first.part,text:s});put(current);current=[];used=0;s='';}
          s+=g;used+=w;
        }
        if(s)current.push({...first.part,text:s});
        continue;
      }
      if(used&&used+gap+size>inner){put(current);current=[];used=0;if(++count>=maximum)return;}
      else if(gap){current.push({...first.part,text:' '});used++;}
      if(size>inner){const fit=clip(tokens.map(x=>({...x.part,text:x.text})),inner-1);current.push(...fit.parts,{...first.part,text:'…'});used=inner;}
      else tokens.forEach((x,i)=>{if(i&&x.gap){current.push({...x.part,text:' '});used++;}current.push({...x.part,text:x.text});used+=measure(x.text);});
    }
    if(current.length)put(current);
  }
  const routes=model.routes||[];
  // Fleet's shared beat (render_cells `_blink_phase`): one second lit, one second
  // dark, from the same clock as the 100 ms spinner frame.
  const beat=Math.floor(Math.trunc(frame)/10)%2===0;
  const spinGlyph={text:SPIN[Math.abs(Math.trunc(frame))%SPIN.length],spin:true};
  // What runs here blinks or spins: the host keeps its beat only while one is
  // painted. A blinking part carries `beat`, a spinning one `spin`; the beat is
  // read from the rows this paint finally shows, so a route the height dropped
  // keeps nothing turning.
  const pulse=(value)=>({...text(value,beat?'g_work':'g_work_off'),beat:true});
  // The session's own model: the native selection when it is shown, else Fleet's.
  function selectedParts(){
    const list=v=>Array.isArray(v)?v:[];
    const nativeModel=native.model&&(native.model!==model.model_value||!list(model.selected).length||
      harness==='codex'&&(native.effort||'')!==(model.effort_value||''));
    // The native's own model name takes the color the backend gave it (its family's, else the
    // harness's, as route rows); until that arrives for a new name, the harness's color.
    const nativePart=model.native_model_part&&model.native_model_part.text===native.model?{...model.native_model_part,text:native.model}:
      text(native.model,['claude','codex','opencode'].includes(harness)?'hb_'+harness:'loc_repo');
    return nativeModel?[nativePart,...(native.effort?[text(' '+native.effort)]:[])]:
      list(model.selected).length?model.selected:line(t('checking','Checking'));
  }
  if(folded)return foldedView();
  // Spec rule 49 (c), as the person changed it (11-15: "최소로 접었을때 패널이 좀 못생겼어 ... 전체를 한줄로만
  // 만들자"): folded (by itself or by hand, beside or under the native area) the panel is one row under
  // the native area, whatever the window's height and whatever it shows: the session (the state glyph
  // and number, the project, the model and effort, `CTX` with its gauge, 5h, 7d) │ the answer wait
  // (`◑답 대기 N` in its red, only while one waits; compaction imminent and a tidy notice stand in the
  // same place, after it) │ the routes (`4 ROUTE ⠏2 ✕1`, no titles) │ `MESSAGES` with the sessions the
  // recent messages came from or went to (`← [e7] → [73]`: each way and session once, the newest first,
  // `+N` for those that do not fit) … `▴` at the right end. A group with nothing in it does not stand.
  // Short of cells, in this order: the reset times, the branch, the effort, the model windows (Fable's),
  // 7d, 5h, OpenCode's MCP count, the model, the messages' numbers (their count stays), MESSAGES, the
  // project, the windows at Fleet's red level (they outlast the other windows; the last first), the notices, the
  // CTX bar (its percent stays), the routes' counts by state, and narrower than 44 cells `CTX` itself; the glyph and number, the wait, `N ROUTE` and `▴` stay. Nothing wraps. A press on the wait opens the question
  // popup, on the routes the routes popup, on MESSAGES its popup; anywhere else, and `▴`, opens the
  // panel. No frame, gear, beat or moving rule: only the state glyph turns.
  function foldedView(){
    const own=LIVE[state];
    const plain=model.no_color===true||cfg.theme==='mono';
    // 11-15: the answer wait blinks on Fleet's one-second beat (not with `rule motion` off, mono, NO_COLOR
    // or fewer than 256 colors, as the frame's breath).
    const blinking=cfg.rule_motion!=='off'&&!plain&&(model.colors??256)>=256;
    const P=v=>Array.isArray(v)?v.filter(p=>p&&typeof p==='object'):[];
    const size=parts=>parts.reduce((n,p)=>n+measure(clean(p.text)),0);
    const cut=(parts,limit)=>size(parts)<=limit?parts:limit<1?[]:[...clip(parts,limit-1).parts,text('…','dim')];
    const bar=[text(' │ ','dim')];
    const joinAll=groups=>groups.filter(g=>g.length).flatMap((g,i)=>i?[...bar,...g]:g);
    // The session.
    const tag=/^\[[^\]?]{1,16}\]$/.test(String(model.tag||''))?clean(String(model.tag).slice(1,-1)):'';
    const glyph=own?[{...text(own[0]==='spin'?spinGlyph.text:own[0],own[0]==='spin'&&['claude','codex','opencode'].includes(harness)?'hb_'+harness:own[1]),...(own[0]==='spin'?{spin:true}:{}),role:'session'}]:[];
    const number=tag?[text('[','dim'),model.steward===true?{...text(tag,'tag_steward'),role:'steward',...(plain?{bold:false,dim:false}:{})}:{...text(tag,own?own[1]:'dim'),role:'session'},text(']','dim')]:[];
    const lead=[...glyph,...(glyph.length&&number.length?[text(' ')]:[]),...number];
    const project=Array.isArray(model.repo_side)?P(model.repo_side):P(model.repo).filter(p=>!/^\[[^\]]*\] ?$/.test(String(p.text)));
    // `CTX` stands for the word `context` (a backend without `context_side` has its word taken off here, as the open panel's).
    const unworded=parts=>{const head=parts[0],rest=String(head?.text??'').replace(/^context /,'');return !head||rest===String(head.text)?parts:rest?[{...head,text:rest},...parts.slice(1)]:parts.slice(1);};
    const selected=selectedParts(),gauge=Array.isArray(model.context_side)?P(model.context_side):unworded(P(model.context));
    // The gauge without its bar: the percent alone.
    const percent=gauge.filter(p=>!/^[━─]+$/.test(clean(p.text))).map((p,i)=>i?p:{...p,text:clean(p.text).replace(/^\s+/,'')}).filter(p=>p.text);
    const windows=[];let current=[];
    for(const part of P(model.quota)){if(String(part.text)===' │ '){if(current.length)windows.push(current);current=[];}else current.push(part);}
    if(current.length)windows.push(current);
    const quotaParts=new Set(windows.flat());
    const kind=g=>{const label=g.map(part=>String(part.text)).join('').trim().split(/\s+/)[0];return label==='7d'?'week':/^\d+[mhd]$/.test(label)?'window':'model';};
    // The checkout after the project, as Fleet's session row writes it (` (branch)`, twelve cells at most).
    const branchName=clean(String(P(model.git_side)[0]?.text??'')).trim().split(/\s+/)[0]||'';
    const branch=branchName&&project.length?[text(' ('+(measure(branchName)>12?clip([text(branchName)],11).parts.map(x=>x.text).join('')+'…':branchName)+')','dim')]:[];
    // The answer wait, then compaction imminent and a tidy notice, in the same place.
    const wait=model.wait?[{...text(clean(model.wait),'g_blocked'),role:'accent',...(model.no_color===true?{bold:true}:{}),...(blinking?{blink:true}:{})}]:[];
    const tidy=typeof model.tidy_notice==='string'?clean(model.tidy_notice).trim():'';
    // 11-16 (the person: "알림이 알림이 아니라 경고 같아서"): a notice of something that ended well (`tidy_quiet`)
    // reads dim, without `⚠`; what leaves the person something to do keeps the caution look.
    const notices=[...(model.warning?[[text('⚠ ','lvl_r'),text(clean(model.warning),'lvl_r')]]:[]),
      ...(tidy&&!model.answerable?[model.tidy_quiet===true?[text(tidy,'dim')]:[text('⚠ ','lvl_y'),text(tidy,'lvl_y')]]:[])];
    // The routes: the count first, the name tag dim, then the counts by state.
    const counted=routes.slice(0,Math.max(0,model.route_count??routes.length));
    const total=Number.isInteger(model.route_total)&&model.route_total>0?model.route_total:counted.length;
    const label=clean(model.route_label||'').trim().replace(/^route (\d+)/,'$1 ROUTE')||(total?total+' ROUTE':'');
    const labelMatch=/^(\d+) ROUTE(.*)$/u.exec(label);
    const routeHead=labelMatch?[text(labelMatch[1],'loc_repo'),text(' '),{...text('ROUTE','dim'),role:'title'}]:label?[{...text(label,'dim'),role:'title'}]:[];
    const tally=labelMatch&&labelMatch[2].trim()?[text(' '+labelMatch[2].trim(),'dim')]:[];
    // The messages: the way and the other session of each, once, the newest first.
    const seen=new Set(),pairs=[];
    for(const m of P(model.messages).slice().reverse()){const who=clean(m.who).trim(),way=clean(m.way).trim();
      if(!who||!way||seen.has(way+who))continue;seen.add(way+who);pairs.push([text(way,way==='←'?'lvl_g':'loc_repo'),text(' '+who,'loc_repo')]);}
    const messagesName=[{...text('MESSAGES','dim'),role:'title'}];
    const messageGroup=(numbers,room)=>{
      if(!pairs.length)return [];
      if(!numbers)return [...messagesName,text(' '+pairs.length,'loc_repo')];
      // As many as fit in `room`, the newest first, `+N` for the rest.
      for(let k=pairs.length;k>=1;k--){const more=pairs.length-k,row=[...messagesName,...pairs.slice(0,k).flatMap(p=>[text(' '),...p]),...(more?[text(' +'+more,'dim')]:[])];
        if(size(row)<=room||k===1)return row;}
      return messagesName;
    };
    const room=Math.max(0,width-2);
    // Each step lets one more thing go; the first that fits is drawn. (11-15, review A5: past the last
    // step the cell before `▴` is taken too, and then the session's number gives way, the glyph staying,
    // so the wait and `N ROUTE` stand whole from 30 cells.)
    // 11-16 (review of #1662, the old notice row's `⚠ 5h 92%`): a window at Fleet's red level (the backend marks its
    // parts `level: red`) outlasts the other windows and goes after the project, the last of the red ones first;
    // then the notices (compaction imminent) go.
    const redOf=new Map();let reds=0;
    windows.forEach((g,i)=>{if(g.some(p=>p.level==='red'))redOf.set(i,++reds);});
    const redSteps=Array.from({length:reds},(_,i)=>'red'+(reds-i));
    const steps=['resets','branch','effort','modelWindows','week','windows','mcp','model','numbers','messages','project',...redSteps,'notices','bar','tally','ctx','tight','number'];
    const build=(gone,noticeRoom=Infinity)=>{
      let q=windows.map((g,i)=>({g,red:redOf.get(i)||0}));
      if(gone.has('resets'))q=q.map(e=>({...e,g:e.g.filter(part=>!/^\s*\(↻/.test(String(part.text)))}));
      const keep=e=>e.red>0&&!gone.has('red'+e.red);
      if(gone.has('modelWindows'))q=q.filter(e=>kind(e.g)!=='model'||keep(e));
      if(gone.has('week'))q=q.filter(e=>kind(e.g)!=='week'||keep(e));
      if(gone.has('windows'))q=q.filter(e=>kind(e.g)!=='window'||keep(e));
      const m=gone.has('model')?[]:gone.has('effort')?selected.slice(0,1):selected;
      const c=gauge.length&&!gone.has('ctx')?[text('CTX ','dim'),...(gone.has('bar')?percent:gauge),...(!gone.has('mcp')&&P(model.mcp).length?[text(' │ ','dim'),...P(model.mcp)]:[])]:[];
      const lead2=gone.has('number')?glyph:lead;
      const head=[...lead2,...(!gone.has('project')&&project.length?[...(lead2.length?[text(' ')]:[]),...project,...(gone.has('branch')?[]:branch)]:[])];
      const session=[head,m,c,...q.map(e=>e.g)];
      const n=gone.has('notices')?[]:notices.map(x=>size(x)<=noticeRoom?x:cut(x,Math.max(3,noticeRoom)));
      const route=routeHead.length?[...routeHead,...(gone.has('tally')?[]:tally)]:[];
      const groups=[...session.map(g=>({parts:g})),...(wait.length?[{parts:wait,action:'question'}]:[]),...n.map(x=>({parts:x})),
        ...(route.length?[{parts:route,action:'popup:ROUTE',route:true}]:[])];
      const before=size(joinAll(groups.map(g=>g.parts)));
      const msg=gone.has('messages')?[]:messageGroup(!gone.has('numbers'),room-before-3);
      if(msg.length)groups.push({parts:msg,action:'popup:MESSAGES'});
      return groups.filter(g=>g.parts.length);
    };
    let groups=null;const gone=new Set();
    const limit=()=>gone.has('tight')?Math.max(0,width-1):room;
    for(let i=0;i<=steps.length&&!groups;i++){
      if(i)gone.add(steps[i-1]);
      let g=build(gone);
      if(size(joinAll(g.map(x=>x.parts)))<=limit()){groups=g;break;}
      // A notice's words are cut before the next value goes, while six cells of them stay.
      if(notices.length&&!gone.has('notices')&&redSteps.every(x=>gone.has(x))){const over=size(joinAll(g.map(x=>x.parts)))-room,longest=Math.max(...notices.map(size));
        if(longest-over>=8){g=build(gone,longest-over);if(size(joinAll(g.map(x=>x.parts)))<=room){groups=g;break;}}}
    }
    if(!groups)groups=build(gone);
    const spans=[],parts=[];let x=0;
    groups.forEach((g,i)=>{if(i){parts.push(...bar);x+=3;}const w=size(g.parts);if(g.action)spans.push({left:x,right:x+w-1,action:g.action});parts.push(...g.parts);x+=w;});
    const body=cut(parts,limit());
    const row=[...body,text(' '.repeat(Math.max(0,width-1-size(body)))),text('▴','dim')];
    const out=[row];while(out.length<height)out.push([text(' '.repeat(width))]);
    const hits=[];
    for(const sp of spans)if(sp.left<limit())hits.push({row:0,left:sp.left,right:Math.min(sp.right,limit()-1),action:sp.action});
    hits.push({row:0,left:0,right:width-1,action:'unfold'});
    const shown=new Set(body);
    const painted=appearance(out,{...cfg,shade:'none'},{colors:model.colors??256,noColor:model.no_color===true,background,harness,ground});
    const spins=out.map((r,i)=>r.some(part=>part.spin)?i:-1).filter(i=>i>=0);
    const groupsPainted=['head',...(groups.some(g=>g.parts.some(p=>p.text==='CTX '))?['context']:[]),...(body.some(part=>quotaParts.has(part))?['quota']:[]),
      ...(wait.length&&body.some(p=>wait.includes(p))?['wait']:[]),...(groups.some(g=>g.route)?['route']:[])];
    const color=own&&own[1]!=='g_work_off'?own[1]:'dim';
    // The wait's cells, swapped by the host between the two reds on Fleet's beat (only those cells).
    const cells=blinkCells(out,measure,clean,0,1);
    const look={...cfg,shade:'none'},paint={colors:model.colors??256,noColor:model.no_color===true,background,harness,ground};
    const motion=cells.length?{cells,at:tick=>appearance([cells.map(c=>({...c.blink,text:c.ch,blinkTone:blinkTone(tick)}))],look,paint)[0],
      next:tick=>blinkNext(tick)}:null;
    return {rows:painted,hits,color,groups:[...new Set(groupsPainted)],animated:spins.length>0||!!motion,spins,motion,folded:true};
  }
  // Spec rule 49 (a), (b), (e): the panel's last row inside carries the fold button at its right end and,
  // three cells left of it, the gear `⚙` (both dim). 11-16 (the person: "접는게 하단 접힘인데, 여전히 화살표가
  // 우측이고, 위치 자체도 직관적이지 않음"): the button points where the panel folds to, `▾` (the strip under the
  // native area) in every placement, and stands where the strip's `▴` opens it again (a right panel's last
  // row's right end: folding and opening are one place). Their presses stay apart (the cell between them is
  // neither's). The row stays however short rows run, so the panel can always fold; whatever shares it
  // (5h/7d) takes the cells left of the buttons.
  const foldMark='▾';
  const BUTTONS=5;
  function footRow(left=[]){
    const at=content.length+1,room=Math.max(0,width-4-BUTTONS-1);
    const all=left.reduce((n,p)=>n+measure(clean(p.text)),0);
    const kept=all<=room?left:room>=4?[...clip(left,room-1).parts,{...(left.at(-1)||text('')),text:'…'}]:[];
    const used=kept.reduce((n,p)=>n+measure(clean(p.text)),0);
    hits.push({row:at,left:width-8,right:width-6,action:'settings'});
    hits.push({row:at,left:width-4,right:width-2,action:'fold'});
    return [...kept,text(' '.repeat(Math.max(0,width-4-BUTTONS-used))),text('⚙','dim'),text('   '),text(foldMark,'dim')];
  }
  // The last row placed; beside the native area it stands on the panel's last row inside.
  // Rows past the panel's own give way to it: the head's last rows first (the first head row
  // stays, and a box below keeps both its borders), then whatever runs past the end.
  function lastRow(left,groups,head=0,floor=1){
    const rows=height-2;
    for(let over=content.length-(rows-1);over>0&&head>floor;over--){
      const at=--head;content.splice(at,1);contentGroups.splice(at,1);
      for(let i=hits.length-1;i>=0;i--){if(hits[i].row===at+1)hits.splice(i,1);else if(hits[i].row>at+1)hits[i].row--;}
      if(routeArea&&routeArea.top>at+1){routeArea={...routeArea,top:routeArea.top-1,bottom:routeArea.bottom-1};}
    }
    if(content.length>rows-1){content.length=rows-1;contentGroups.length=rows-1;for(let i=hits.length-1;i>=0;i--)if(hits[i].row>rows-1)hits.splice(i,1);}
    if(fill)while(content.length<rows-1)add([]);
    add(footRow(left),undefined,groups);
  }
  // Spec rule 52: the thin rule under the metadata is the plain thin `─` in every state; the
  // session's moving state is the outer frame's (below).
  // Spec rule 47 (11-15 panel polish 4): this session's own state (not a route's) moves the frame or
  // the head rule, by the setting `rule motion` (`on`, saved before 11-15, reads as `rule`). Running:
  // `rule` keeps the frame still and lit and passes a light over the head rule, `border` sends one arc
  // round the frame, `scanners` a wave. An answer or confirmation wait breathes the whole frame red
  // under every setting but `off`. Anything else, and `off`, mono, NO_COLOR, eight colors or the
  // settings screen: the still frame in the state's color and the plain rule. The host repaints only
  // the changed cells, at the frames they change.
  const borderColors=model.colors??256;
  const motionSetting=OPTIONS.rule_motion.includes(cfg.rule_motion)?cfg.rule_motion:'rule';
  const borderStill=motionSetting==='off'||model.no_color===true||cfg.theme==='mono'||borderColors<256;
  const running=!borderStill&&LIVE[state]?.[0]==='spin';
  const moving=borderStill?'':state==='blocked'?'breathe':running&&motionSetting!=='rule'?motionSetting:'';
  const ruleMoving=running&&motionSetting==='rule';
  const breathSteps=borderColors>256?BORDER_BREATHE_STEPS:BORDER_BREATHE_STEPS_256;
  // Correction 8 (11-13): `since` is the frame this state began (the host's). The motion is already
  // out on that very paint (the arc's head just right of the head's words, the rule's light coming
  // in) and the breath starts at its brightest. Without it the beat runs on the clock alone.
  const anchored=Number.isFinite(since),borderTick=t=>anchored?Math.trunc(t)-Math.trunc(since):Math.trunc(t);
  const ruleTick=t=>borderTick(t)+(anchored?1:0);
  // Spec rule 52: the thin rule under the metadata; under `rule` while the session runs, its cells
  // carry the light (`rule` marks them, so the host gets them as the moving cells).
  // 11-22: the light runs over the cells of the SESSION head's rule alone (`n` of them: not the name, not the value), whatever length that rule has.
  const ruleLook=(i,tick,n)=>{const level=scanLevel(ruleTick(tick),i,n);
    return level?{...text('─','g_spin'),role:'orbit',tone:'scan',level,rule:true}:{...text('─','dim'),role:'messages',rule:true};};
  const ruleParts=n=>ruleMoving?Array.from({length:n},(_,i)=>ruleLook(i,frame,n)):[{...text('─'.repeat(n),'dim'),role:'messages',rule:true}];
  let ruleLen=1;
  // Values the host could not refresh for a while are shown, not claimed:
  // nothing spins and the frame takes no route state (spec rule 12).
  const stale=model.stale===true;
  const live=r=>!stale&&r?.kind==='working';
  // A route's glyph: a working route spins on the frame like Fleet's route mark.
  // A finished result that did not pass (its `outcome_key` is the failure's) takes the failure's mark and hue.
  // 11-17 (route zones, the person: "그래도 컬러는 전부 달라야하지 않을까"): the `●` and the spinner of a route of the `direct` zone
  // wear that zone's color (a lit beat in it, a dark beat dimmed); a `dispatch` route's are the working green they were, a
  // request's arrow the request color (`requestForms`). A failure's, a result's and a wait's mark keep the state's own.
  // 11-18 (the harness spinner, below): a spinner on a line that names its harness (`routeGlyph` with `h`) turns in that harness's
  // color before this, so a `direct` zone's working owner line spins in its harness's color; the zone's color stays on the `●`, on a
  // spinner whose line names no harness, and on the zone's other marks.
  const zonePaint=(r,part)=>{
    const look=r&&r.zone==='direct'?styles.zone_direct:null;
    return look&&(part.spin||part.text==='●'||/^[\u2800-\u28ff]$/.test(String(part.text)))?{...part,...look,dim:part.dim===true||look.dim===true}:part;
  };
  // 11-18 (the person: "스피너 컬러도 하네스에 맞추고"): the spinner of a line that names its harness (`h`, that line's own harness part)
  // turns in that harness's color, on every face (a deep pair on the light face, as the harness name's own); a mark that is not the
  // spinner (`●`, `✕`, `✓`), a route's first line and a line with no known harness keep the state's own color.
  const harnessSpin=(g,h)=>h&&Number.isInteger(h.foreground)?{...g,foreground:h.foreground,bold:false,dim:false}:g;
  // 11-27 (the eight marks): a route that waits on the person's answer reads `◑` from its state, whatever glyph an older backend
  // sent for it (`●`); every other state keeps the backend's glyph.
  const routeGlyph=(r,h)=>{const g0=r.paint?.glyph||text('·'),g=r.kind==='blocked'?{...g0,text:'◑'}:g0;if(live(r))return h&&Number.isInteger(h.foreground)?harnessSpin({...g,...spinGlyph},h):zonePaint(r,{...g,...spinGlyph,role:'state:working'});return zonePaint(r,{...g,role:'state:'+(r.kind==='done'&&r.outcome_key==='g_dead'?'dead':r.kind||'idle')});};
  // A finished route's row leads its title with the result word (`FAIL · title`), so a cut title keeps it.
  // (12-07: with no title the result word stands alone, and no `·` follows it.)
  const titleOf=(r,fallback='·')=>{const won=(r.kind==='done'||r.kind==='dead')&&r.state==='done'&&r.outcome?[text(r.outcome,r.outcome_key||'lvl_g')]:[],name=r.title||(won.length?'':fallback);
    return [...won,...(won.length&&name?[text(' · ','dim')]:[]),...(name?line(name,'loc_repo'):[])];};
  const join=(groups,sep=' · ')=>groups.filter(g=>g&&g.length).flatMap((g,i)=>i?[text(sep),...g]:g);
  const asking=!!model.answerable;
  {
    // Spec C3 (2026-11-11): session, model/context, the answer wait and the task
    // first; then one row per route and per message, each opened in place by a
    // press; 5h/7d last. Groups are divided by `│`; sections by plain rules.
    const painted=v=>Array.isArray(v)?v:[];
    const size=parts=>parts.reduce((n,p)=>n+measure(clean(p.text)),0);
    const pad=n=>text(' '.repeat(Math.max(0,n)));
    const cut=(parts,limit)=>{const all=size(parts);if(all<=limit)return parts;const fit=clip(parts,Math.max(0,limit-1));return [...fit.parts,{...(fit.parts.at(-1)||text('')),text:'…'}];};
    const joined=(groups,sep=' │ ')=>groups.filter(g=>g.length).flatMap((g,i)=>i?[text(sep),...g]:g);
    // The doers' identity rule (`whoOf`, below) fits the session's own MODEL row too (11-27), so its words and the role column's
    // names are known before the rows above the route box are laid out.
    const spaced=values=>values.filter(x=>x.length).flatMap((x,i)=>i?[text(' '),...x]:x);
    const ROLE=new Set(['owner','worker','frame','alt']),ROLE_CELLS=6;   // (`worker`, the longest: one column for every route)
    let unitLabel='';      // the unit's short name on the route being drawn (a unit route's role word)
    const roled=role=>ROLE.has(role)||(!!unitLabel&&role===unitLabel);
    // A narrow panel gives up the lead rule, then whole words from the end of the label:
    // `route N` (beside the native area `N ROUTE`, spec rule 45 (a)) shows whole or not at
    // all, never as a shorter number.
    const counted=words=>{if(words.length>1&&(words[0]==='route'||/^\d+$/.test(words[0])&&words[1]==='ROUTE'))words.splice(0,2,words[0]+' '+words[1]);return words;};
    const fitted=label=>{
      if(size([text('── '),...label,text(' ')])<=inner)return [text('── '),...label,text(' ')];
      const all=label.map(p=>clean(p.text)).join(''),words=counted(all.split(' '));
      let keep='';
      for(const word of words){const next=keep?keep+' '+word:word;if(measure(next)>inner)break;keep=next;}
      const out=[];let left=keep.length;
      for(const p of label){const t=clean(p.text).slice(0,left);if(t)out.push({...p,text:t});left-=t.length;}
      return keep&&measure(keep)<inner?[...out,text(' ')]:out;
    };
    const rule=(label)=>{const head=label.length?fitted(label):[];return [...head,text('─'.repeat(Math.max(0,inner-size(head))))];};
    const selected=selectedParts();
    // Spec rule 15: the repo row carries the project only; Git takes the row below. Spec rule
    // 29: the session number moves to the top border, so the row keeps `hearting/`.
    let head=painted(model.head),git=painted(model.git);
    if(!Array.isArray(model.git)){const at=head.findIndex(p=>/^ \(/.test(String(p.text)));if(at>=0){git=[{...head[at],text:String(head[at].text).slice(1)},...head.slice(at+1)];head=head.slice(0,at);}}
    const repo=Array.isArray(model.repo)?painted(model.repo):head.filter(p=>!/^\[[^\]]*\] ?$/.test(String(p.text)));
    const jobs=painted(model.jobs),work=painted(model.work),quota=painted(model.quota),mcp=painted(model.mcp);
    // OpenCode's MCP count stays beside the model and context (its native sidebar is hidden).
    // 11-16 (the person: "금액은 대신 opencode에선 옮겨도 되고"): OpenCode's cost, which stood in the bottom line of its own
    // screen, stands after the context (and the MCP count) in that window's panel only.
    const cost=painted(model.cost);
    const contextParts=mcp.length||cost.length?joined([painted(model.context),mcp,cost]):painted(model.context);
    // A wait answered elsewhere (11-14): one dim line of where, never part of the count.
    const guide=typeof model.wait_guide==='string'?clean(model.wait_guide).trim():'';
    // 11-15 (popup design E): the answer wait's count leads the QUESTIONS section's head (below).
    // Spec rule 29 (b): the session's own content, Fleet's TITLE and NOW (rule 28's value;
    // bright while the session works or waits, as Fleet's NOW cell).
    const title=clean(model.session_title||'').trim(),now=clean(model.now||'').trim();
    const nowKey=state==='working'||state==='submitting'||state==='blocked'?'loc_repo':'dim';
    const tidy=typeof model.tidy_notice==='string'?clean(model.tidy_notice).trim():'';
    const top=[],spacers=new Set(),metaGaps=new Set(),optional=new Set(),gitRows=new Set(),jobRows=new Set(),topGroups=new Map(),heldRows=new Set();
    // 11-21: the STATUS and BACKLOG parts under the REPO group: each a head row and its first items (all of them `listRows`). They are laid out last, after
    // everything else has its rows (the same layout a window without them has): they take the empty rows and, short of those, rows MESSAGES and MEM fold; they are the first to go.
    const lists=[],listRows=new Set(),listHeads=new Map(),listItemAt=new Map();
    let repoAt=-1,repoButtons=null,sessionAt=-1;
    // The width of the rows under a group head: one cell less (`IND`, below) for what is laid out in them.
    const narrow=fn=>{const was=inner;inner=Math.max(1,was-(side?1:0));try{return fn();}finally{inner=was;}};
    // A value that runs over several rows (spec rule 29 (c)): its rows after the first go
    // first when rows run short, and the first row then ends in `…`.
    const extra=new Set(),oneRow=new Map();
    const mark=(from,...names)=>{for(let i=from;i<top.length;i++)topGroups.set(i,[...(topGroups.get(i)||[]),...names]);};
    // The Git row is cut within its own row; short of rows, it is the first to go.
    const putGit=(parts=git)=>{if(parts.length){gitRows.add(top.length);top.push(cut(parts,inner));mark(top.length-1,'git');}};
    const put=(rows,parts,max)=>{const out=[];wrap(parts,max,undefined,out);rows.push(...out);};
    // Every row a value takes at `width` cells, broken at word boundaries (a word wider
    // than a row goes on by character cells).
    const wrapAll=(parts,width)=>{const out=[],was=inner;inner=Math.max(1,width);try{wrap(parts,Infinity,undefined,out);}finally{inner=was;}return out.length?out:[[]];};
    // Spec rule 30 (b), (d): a content row's label (dim, Fleet's word) stands in one
    // column and every value starts at the same cell; its next rows start there too.
    // Narrower than 30 cells inside, the labels go before any value is cut.
    const labelWidth=inner>=30?7:0;
    // 11-22: beside the native area the rows under a group head stand one cell in (GIT, PEERS, STATUS, BACKLOG; MODEL, CTX, TITLE, NOW), their items two.
    const IND=side?1:0;
    // A row that ends a value cut short: its last cell becomes `…` (spec rule 36 (c), 37 (b)).
    const ellipsis=(row,limit)=>{const all=size(row);if(all+1<=limit)return [...row,{...(row.at(-1)||text('')),text:'…'}];
      const fit=clip(row,Math.max(0,limit-1));return [...fit.parts,{...(fit.parts.at(-1)||text('')),text:'…'}];};
    // `tail` stands after the value's last row and keeps its cells (the `›` of a row a press opens). The value is cut
    // and wrapped as it is without it: the tail takes room only where the last row has it, else it stands at that
    // row's end as `…›`, so neither the value's rows nor any row around them depend on the tail.
    // 11-22: the mark stands at the row's right end (`pad` cells before it), the one place a press's `›` is looked for.
    const tailed=(row,limit,tail)=>{
      if(!tail.length)return row;
      const mark=tail.filter(x=>clean(x.text).trim());
      if(size(row)+size(tail)<=limit)return [...row,pad(limit-size(row)-size(mark)),...mark];
      // A row `cut` already ended in `…` loses that mark first (one `…` only), and the cells a wide character left
      // empty at the cut stand between `…` and `›`, so the `›` is always the row's last cell.
      const last=row.at(-1),ends=last&&clean(last.text).endsWith('…'),bare=ends?[...row.slice(0,-1),...(clean(last.text).length>1?[{...last,text:clean(last.text).slice(0,-1)}]:[])]:row;
      const fit=clip(bare,Math.max(0,limit-2));
      return [...fit.parts,{...(fit.parts.at(-1)||text('')),text:'…'},pad(limit-2-fit.used),tail.at(-1)];
    };
    const field=(label,parts,max=Infinity,tail=[])=>{
      const lead=[pad(IND),...(labelWidth?[text(label.padEnd(labelWidth),'dim')]:[])],rest=[pad(IND+labelWidth)],room=inner-IND-labelWidth;
      let rows=wrapAll(parts,room);const from=top.length;
      if(rows.length>max){rows=rows.slice(0,max);rows[max-1]=ellipsis(rows[max-1],room);}
      rows.forEach((row,i)=>{top.push([...(i?rest:lead),...(i===rows.length-1?tailed(row,room,tail):row)]);if(i)extra.add(top.length-1);});
      if(rows.length>1)oneRow.set(from,[...lead,...tailed(cut(parts,room),room,tail)]);
    };
    // Spec rules 37 (a), 41: beside the native area the worktree count stands beside the
    // repository name (`REPO hearting · wt 12`) and the Git row keeps the branch, whether it
    // is up to date and the warnings (`GIT    main ✓`), the labels as TITLE's and NOW's.
    const worktrees=painted(model.worktrees),sideGit=Array.isArray(model.git_side)?painted(model.git_side):git;
    const sideRepo=Array.isArray(model.repo_side)?painted(model.repo_side):repo;
    const labelled=(label,parts)=>[...(IND?[pad(IND)]:[]),...(labelWidth?[text(label.padEnd(labelWidth),'dim')]:[]),...parts];
    // 11-17 (the person's PEERS sketch): `PEERS  [c7] ⚑  ─ [d4] [3b]`: the supervising session, its flag, two cells, a dash, then the
    // ones it supervises; the same order from every window. Each number is its harness's color (this window's own bold),
    // the flag alone Fleet's steward pink, the dash and the `·` between two groups dim. No state of any session. Short of
    // cells the last numbers go from the back and the count of the ones a group lost stands inside that group (`[3b] ⚑ ─
    // +2`), never after another group's. A group keeps its head (`[x] ⚑ ─`) while that fits, else the group goes whole,
    // and no count is put on the groups left; a window with no relation has no row.
    // A session's Fleet number as PEERS draws it (`[c2]`): its harness's color, this window's own bold (12-16: the discussion boxes draw theirs so too).
    const peerNumber=e=>{const h=/^hb_(claude|codex|opencode)$/.exec(e.key||'');
      return {...text('['+clean(e.tag)+']',e.key||'dim'),...(e.me===true?{bold:true,role:'peer'}:h?{role:'harness-name',harness:h[1],peer:true}:{role:'peer'})};};
    const peerFlag={...text('⚑','tag_steward'),role:'steward',...(model.no_color===true||cfg.theme==='mono'?{bold:true,dim:false}:{})};
    const peerRow=room=>{
      const peers=model.peers&&typeof model.peers==='object'&&Array.isArray(model.peers.groups)?model.peers:null;
      const groups=(peers?peers.groups:[]).filter(g=>g&&g.steward&&Array.isArray(g.members)&&g.members.length);
      if(!groups.length)return [];
      // 11-18 (the person: "PEERS에서 볼드 여부만 해놓으니까 나의 세션이 뭔지 확 안오네, 나머지는 컬러도 조금 어둡게"): this window's number is its harness
      // color, bold (the brightest); every other session's is its harness's one step back (the USAGE names' own `FACES.*.harnessName`;
      // on the light face `FACES.light.peerOther`, the lighter step, so it never equals this window's deep hue), drawn as that
      // face's fixed color, never the terminal's dim, plain. No color: weight alone tells them apart, as before.
      const number=peerNumber,flag=peerFlag;
      const build=keep=>{
        const out=[];let rest=keep;
        for(const g of groups){
          const take=Math.min(rest,g.members.length),lost=g.members.length-take;rest-=take;
          const piece=[number(g.steward),text(' '),flag,text('  '),text('─','dim'),...g.members.slice(0,take).flatMap(e=>[text(' '),number(e)]),
            ...(lost?[text(' +'+lost,'dim')]:[])];
          const next=[...out,...(out.length?[text(' · ','dim')]:[]),...piece];
          // A group with no number left stands only where its head and its count fit; else it, and those after it, go.
          if(!take&&size(next)>room)break;
          out.splice(0,out.length,...next);
        }
        return out;
      };
      const total=groups.reduce((n,g)=>n+g.members.length,0);
      for(let keep=total;keep>=1;keep--){const row=build(keep);if(size(row)<=room)return row;}
      return cut(build(1),room);
    };
    // (11-26, panel B: STATUS lists nothing and BACKLOG lists the items the backend chose in the state-first form: `listHeadOf` and `backlogLine`, below.)
    // 11-15 (the person: "현황은 REPO 옆에 버튼을 만드는게 나을거 같은데"), 11-20 ("현황은 미리보기 없이 버튼만 만들자"), 11-21 (the person: "버튼을 REPO의 아래에
    // 각각을 두고 +? 숫자 띄우고 백로그랑 현황을 나열하자" / "각각 3줄 정도씩 목록으로 만들고 추가분을 +? 형식으로"): beside the native area the REPO group ends in a STATUS
    // part and a BACKLOG part, each a section head (` STATUS +2        ›`, one cell in, no rule, a press opens that popup) and its first three items (one row each; a press
    // opens the popup standing on it); `+N` on the BACKLOG head counts named topics. The REPO row has no button. In the bottom
    // layout the first row ends in the two buttons `STATUS +N ›  BACKLOG +N ›` (nothing is listed there). `status_doc` and `backlog_doc` are
    // `{word, has_doc, items: [{mark, text, key}], total}` (the host's; no artifact root: neither); a document that is not there is dim, and pressable.
    const docOf=v=>v&&typeof v==='object'&&clean(v.word).trim()?v:null;
    const statusDoc=docOf(model.status_doc),backlogDoc=docOf(model.backlog_doc);
    const topActions=new Map();let tabGapAt=-1;
    // One bottom-layout button of a document at a stage (0: word, count and `›`; 1: word and `›`; 2: `›`), its pieces.
    const listTotalOf=doc=>Math.max(0,Math.min(Number.isInteger(doc.total)?doc.total:0,99999));
    // 11-22 (the person: "알파벳 하나가 아니라 그래도 적절히 3~4자로 약어든 단어든 붙이는게 맞지"): a BACKLOG item's sort word and its colour (colours of the table the panel has).
    // 11-26 (scheme A): the kinds are FIX, TASK, NOTE (the earlier `improve` is read as TASK by the backend); only the words changed here.
    const KIND_WORDS={fix:{word:'FIX',key:'lvl_y'},task:{word:'TASK',key:'lvl_g'},note:{word:'NOTE',key:'dim'},tbd:{word:'TBD',key:'dim'}};
    // Every panel layout uses the same backlog badge. Ranked previews do not reduce the count.
    const topicBadge=doc=>{
      const n=doc.counts?.topics;
      return Number.isInteger(n)&&n>=0?'+'+n+(doc.more===true?'+':''):'';
    };
    // 12-18: a document button in the one button shape (the word and its count, bracketed where
    // no hue shows); stage 0 carries the count, stage 1 the word alone. A document that is not
    // there keeps its dim word, unbuttoned, as before.
    const listButton=(doc,stage,beside=false)=>{
      if(stage>=2)return [];
      const word=clean(doc.word).trim(),has=doc.has_doc===true;
      let badge='';
      if(stage===0&&has){
        if(word==='BACKLOG')badge=topicBadge(doc);
        else if(listTotalOf(doc)>0)badge=(beside?'':'+')+listTotalOf(doc);
      }
      const label=word+(badge?' '+badge:'');
      return has?[buttonPart(label)]:[buttonPart(label,'dim')];
    };
    const buttonDocs=()=>[['STATUS',statusDoc],['BACKLOG',backlogDoc]].filter(([,d])=>d);
    const placeButtons=(docs,stage,b=false)=>{const parts=[],spans=[];let used=0;
      docs.forEach(([n,d],i)=>{const btn=listButton(d,stage,b),gap=i?[text('  ')]:[];parts.push(...gap,...btn);used+=size(gap);spans.push({name:n,left:used});used+=size(btn);});
      return {parts,spans,used};};
    const buildButtons=(lead,made,room,offset)=>{const at=offset+room-made.used;
      return {parts:[...lead,pad(room-size(lead)-made.used),...made.parts],
        actions:made.spans.map((sp,i)=>({left:i?at+sp.left:0,right:i===made.spans.length-1?inner-1:at+made.spans[i+1].left-1,action:'popup:'+sp.name}))};};
    // Spec rule 46: the newest saved memory records (this repository's and the global ones, MEM_MAX at
    // most) stand in their own section under the messages, one row each (below). An older backend
    // sends the newest one as painted pieces only (`3m decision headline`): that one record,
    // without its kind (rule 46 (e)); the head carries no MEM row either way.
    const memItems=(()=>{
      if(!side)return [];
      if(Array.isArray(model.memory_items))return model.memory_items.filter(m=>m&&typeof m==='object'&&clean(m.text).trim()).slice(0,MEM_MAX)
        .map(m=>({kind:clean(m.kind).trim(),age:clean(m.age).trim(),text:clean(m.text).trim(),tier:clean(m.tier).trim(),scope:clean(m.scope).trim(),group:memGroupKey(m.group)}));
      const old=painted(model.memory),body=old.length?clean(old.at(-1).text).trim():'',first=old.length>1?clean(old[0].text).trim():'';
      return body?[{kind:'',age:/^\d+[mhd](?: \d+[mh])?$/.test(first)?first:'',text:body}]:[];
    })();
    const P=v=>Array.isArray(v)?v.filter(p=>p&&typeof p==='object'):[];
    if(side){
      // Spec rule 29 (b), 30 (a): the metadata first, one block (the repository, Git,
      // model and effort, context, jobs, the repo's open work), then one thin rule, then
      // this session's content (title, NOW, the answer wait and a tidy notice). Spec rule
      // 35 (b): inside the metadata one empty row parts [repository, Git] from [model and
      // effort, context]; without Git it parts the repository from the model.
      // 11-26 (panel B; the person: "REPO에 구분줄 없애고, Session 글자 없애고 그냥 구분선을 하나 두고" / "REPO 명 옆에 있는 GIT 브랜치 명은 GIT이라는
      // 단어 자체를 날리고 괄호로 써두자" / "크 변경 사항은 화살표를 위 아래로 녹색 빨간색을 표시하던데? 원래 fleet을 봐봐" / "REPO라는 단어 대신에 적절한
      // 아이콘이 있으면 더 좋고. 애매하면 그냥 REPO를 남겨"): the repository is one row, `REPO   trial (main ↑2 ↓5)  wt 12`: the dim label in the
      // labels' column (PEERS', MODEL's), the name, then in parentheses the GIT row's words in their order and colours (the branch, `✓` or `↑N`
      // `↓N` in Fleet's green and red, the warning; `no-git` outside a repository), then the worktree count. Nothing new is read.
      // Short of cells the row gives way in one order (`repoFit`, below).
      // The rows are still allotted as they were before B (`held`, below): the GIT row's place is kept and stands empty or holds a BACKLOG item.
      const repoLead=wide=>[pad(IND),text(wide?'REPO'.padEnd(7):'REPO ','dim')];
      // (an older backend's Git words, sent without `git_side`, carry their own parentheses: they stand as they are, cut where they do not fit)
      const wrapped=sideGit.length>0&&/^\s*\(/.test(clean(sideGit[0].text))&&/\)\s*$/.test(clean(sideGit.at(-1).text));
      const repoGit=!sideGit.length?[]:wrapped?[text(' '),...sideGit]:[text(' (','dim'),...sideGit,text(')','dim')];
      const repoWt=worktrees.length?[pad(2),...worktrees]:[];
      const repoWhole=(room,withWt=true)=>{
        for(const parts of [...(withWt&&repoWt.length?[[...repoLead(true),...sideRepo,...repoGit,...repoWt]]:[]),[...repoLead(true),...sideRepo,...repoGit],[...repoLead(false),...sideRepo,...repoGit]])
          if(size(parts)<=room)return parts;
        return null;
      };
      // Short of cells (11-26, fixes 1 and 2 of #1863, the supervisor's one order; each gives way only once all before it have): 1. `wt N`; 2. the
      // label column's blanks (`REPO trial (…)`); 3. where the folded buttons stand on this row, their counts, then their words (`›  ›` alone; the
      // two change together: below); 4. the letters of the name and of the branch, the longer of the two first, each down to its first letter and
      // `…` (a wide first letter whole); 5. the Git words, from their end (the warning's letters first, then the arrows). So the buttons fold before a
      // letter of the name or the branch goes, and a wider window never shows a shorter name or branch. A branch the backend already cut
      // (`bl-git-index-lock-1…`) is cut again as it is: the cut's own `…` takes its last cell, so its `…` never goes and no `… …` stands.
      const floorOf=parts=>{const first=[...clean(String(parts[0]?.text??''))][0];return Math.min(size(parts),first?measure(first)+1:0);};
      const repoFit=room=>{
        const whole=repoWhole(room);if(whole)return whole;
        const tight=repoLead(false),[branch,...flags]=wrapped?[]:sideGit,open=text(' (','dim'),close=text(')','dim');
        let n=size(sideRepo),b=branch?size([branch]):0;
        const lead=()=>[...tight,...cut(sideRepo,n),...(branch?[open,...cut([branch],b)]:[])];
        const make=()=>branch?[...lead(),...flags,close]:[...lead(),...(wrapped?repoGit:[])];
        const shrink=(nameMin,branchMin)=>{while(size(make())>room&&(n>nameMin||b>branchMin)){
          if(b>branchMin&&(size(cut([branch],b))>=size(cut(sideRepo,n))||n<=nameMin))b--;else n--;}};
        shrink(floorOf(sideRepo),branch?floorOf([branch]):0);
        const fitted=make();if(size(fitted)<=room)return fitted;
        const gitRoom=room-size(lead())-1;
        return branch&&gitRoom>=1?[...lead(),...cut(flags,gitRoom),close]:cut(fitted,room);
      };
      if(sideRepo.length||sideGit.length){
        // Where the two heads under REPO do not stand the row ends in the two buttons, as the bottom layout's first row does (the same order of giving
        // way: the counts, then the words, then `›` alone, the two together; 11-26, fix 1 of #1863: the numbers mean what the heads' do, `STATUS 5 ›`
        // and `BACKLOG +N ›`). At each of the three the value is tried whole (`wt`, then the label column giving way first: steps 1 and
        // 2 above); only beside `›` alone does `repoFit` cut its letters (steps 4 and 5). A press on a button opens its popup, on the rest of the row
        // the status popup.
        const docs=buttonDocs();
        if(docs.length){
          let made=null;
          for(const stage of [0,1]){const placed=placeButtons(docs,stage,true),room=inner-placed.used-1,whole=repoWhole(room);
            if(placed.used>=inner)break;
            if(whole||stage===1){made=buildButtons(whole||repoFit(Math.max(1,room)),placed,inner,0);break;}}
          repoButtons=made;
        }
        repoAt=top.length;
        if(!sideRepo.length)gitRows.add(top.length);
        top.push(repoFit(inner));mark(top.length-1,'head',...(sideGit.length||worktrees.length?['git']:[]));
      }
      // The GIT row's place, held (`heldRows`: counted as before, drawn as nothing).
      if(sideRepo.length&&sideGit.length){gitRows.add(top.length);heldRows.add(top.length);top.push([]);}
      {const peerParts=peerRow(inner-IND-labelWidth);if(peerParts.length){gitRows.add(top.length);top.push(labelled('PEERS',peerParts));}}
      // 11-21: the STATUS and BACKLOG parts: each a head and its items (what a part shows is chosen after the layout, below).
      // 11-26 (panel B; the person: "STATUS는 그냥 버튼만 만들고 목록은 없애는게 좋겠어. 백로그는 사용자가 말한 우선순위로 최대 3개 정도만 띄우고"): STATUS is
      // its head alone, `STATUS 5 ›`, at every size; BACKLOG its head and the items the backend chose (12-03: the person's priority, then the newest; three at most). The rows
      // the items took before B are held as they were (STATUS's first three items, BACKLOG's first three, as many as the document has), so the rest
      // of the panel keeps its rows; the BACKLOG items stand on those held rows (below, `held`).
      for(const [name,doc] of [['STATUS',statusDoc],['BACKLOG',backlogDoc]]){
        if(!doc)continue;
        const sent=(Array.isArray(doc.items)?doc.items:[]).filter(i=>i&&typeof i==='object'&&clean(i.text).trim()).slice(0,3);
        const items=name==='STATUS'?sent:Array.from({length:Math.min(3,Math.max(sent.length,listTotalOf(doc)))},(_,j)=>sent[j]||{});
        const entry={name,doc,items,chosen:name==='BACKLOG'?sent:[],total:Math.max(sent.length,listTotalOf(doc))};
        listRows.add(top.length);topActions.set(top.length,'popup:'+name);listHeads.set(top.length,entry);top.push([]);
        items.forEach((item,j)=>{const at=top.length;listRows.add(at);heldRows.add(at);listItemAt.set(at,{entry,j});top.push([]);});
        lists.push(entry);
      }
      // 11-20: the SESSION group's head stands where the empty row between the two groups of metadata stood. 11-22: short of rows the head does not
      // go: it takes MODEL's value and MODEL's row (`SESSION Opus 5.5 xhigh ───`), so the group keeps its name and the rows are as many as when it went.
      // 11-26 (panel B): the head is one rule without a word (`rule motion`'s light runs over it); short of rows, where the head took MODEL's row,
      // the rule stands over MODEL's own row on a held row, or goes where there is none.
      metaGaps.add(top.length);top.push(ruleParts(inner));sessionAt=top.length-1;
      {
        // Spec rule 42: `MODEL` as REPO's label (narrower than 30 cells inside, no label, one cell in as the rows of the group above).
        // 11-27 (the person: "패널에서 MODEL + CTX를 그냥 한줄로 고치자. CTX 단어도 필요 없을듯. 라우팅이랑 일관성을 맞추자는것", then
        // "게이지는 놔두고"): the context reading is no row of its own and no word: its gauge and percent end the MODEL row at the right
        // edge, in the level's colors. Short of cells the identity gives up whole words first, in the route doers' order (`whoOf`: the
        // effort, then the runtime; this row names none), then the gauge shortens (Fleet's `context_gauges`, ten cells down to five),
        // then the model name is cut with `…` beside the shortest gauge (six cells of it at least, as this row's cut kept before), and
        // only where no gauge can stand does the percent stand alone. (The route rows' own rule, the five-cell gauge from 50 panel
        // cells and the percent alone narrower, is theirs alone.) With no reading nothing stands there, as on a doer's row.
        // OpenCode's MCP count and cost, which stood after the gauge, take the row under it, in the value column. (A backend without
        // `context_side` has the word `context` taken off its gauge here; one without `context_gauges` has that one gauge.)
        const word=parts=>{const first=parts[0],rest=String(first?.text??'').replace(/^context /,'');
          return !first||rest===String(first.text)?parts:rest?[{...first,text:rest},...parts.slice(1)]:parts.slice(1);};
        const gauge=Array.isArray(model.context_side)?painted(model.context_side):word(painted(model.context));
        // The percent is the gauge's last word (its own part from Fleet; an older backend's one part `━━━━──── 41%` ends in it too).
        const last=gauge.at(-1),value=last?clean(last.text).trim().split(/\s+/).at(-1):'',percent=value?{...last,text:value}:null;
        // The model and the effort as a doer's `model_text` and `effort` (the native selection's effort comes as ` xhigh`).
        const [first,...rest]=selected,tail=rest.filter(x=>clean(x.text).trim());
        const own={model_text:first||null,effort:tail.length?{...tail[0],text:tail.map(x=>clean(x.text)).join('').trim()}:null};
        const lead=labelled('MODEL',[]);
        const given=Array.isArray(model.context_gauges)?model.context_gauges.map(painted).filter(g=>g.length):[];
        const gauges=(given.length?given:[gauge]).slice().sort((a,b)=>size(b)-size(a));
        const ending=(who,reading)=>[...who,pad(inner-size(who)-size(reading)),...reading];
        const readingRow=()=>{
          const M=own.model_text?[own.model_text]:[];
          for(const g of gauges){const room=inner-size(g)-1,who=whoOf(lead,own,'',room);if(who&&size(who)>size(lead)&&size(who)<=room)return ending(who,g);}
          const g=gauges.at(-1),left=inner-size(g)-1-size(lead);
          if(M.length&&size(g)>size([percent])&&left>=Math.min(6,size(M)))return ending([...lead,...cut(M,left)],g);
          const C=[percent],room=inner-size(C)-1;
          return room<1?cut(C,inner):ending(whoOf(lead,own,'',room,true)||cut(lead,room),C);
        };
        top.push(percent?readingRow():whoOf(lead,own,'',inner,true)||cut(lead,inner));
        if(percent)mark(top.length-1,'context');
        const more=joined([mcp,cost]);
        if(more.length)top.push([pad(IND+labelWidth),...cut(more,inner-IND-labelWidth)]);
      }
      if(jobs.length){const from=top.length;const rowsOf=[];narrow(()=>put(rowsOf,jobs,2));top.push(...rowsOf.map(r=>[pad(IND),...r]));mark(from,'jobs');for(let i=from;i<top.length;i++){optional.add(i);jobRows.add(i);}}
      if(work.length){optional.add(top.length);top.push([pad(IND),...cut(work,inner-IND)]);}
      if(model.warning)top.push([pad(IND),...cut(line(model.warning,'lvl_r'),inner-IND)]);
      const content=title||now||(tidy&&!asking);
      // 11-22: no rule between CTX and TITLE any more; the rule `rule motion` moves is the SESSION head's.
      // Spec rule 44: the title's value bold, in this session's harness color (Fleet's `hb_*`;
      // the label stays dim). No color keeps the weight, as the steward's `⚑` (rule 35 (a)).
      const own='hb_'+(['claude','codex','opencode'].includes(harness)?harness:'other');
      if(title)field('TITLE',[{...text(title,own),bold:true}]);
      // 11-17: a press on the NOW row opens the NOW popup (12-18: with no `›` at its end).
      if(now){const from=top.length;field('NOW',line(now,nowKey),Infinity);for(let i=from;i<top.length;i++)topActions.set(i,'popup:NOW');}
      // 12-27 (the person: "사용자가 가장 최근에 말했던게 뭔지를 세션에서 탐색하거나 recap하기가 어려운 문제가 있어"): what they said last in this
      // window, typed or picked as an answer (then what was asked, dim), on one row; a press opens all of it (`saidEntries`). It goes before NOW
      // in a low window.
      const said=model.said&&typeof model.said==='object'?clean(model.said.text).trim():'';
      if(said){
        const asked=clean(model.said.asked||'').trim();optional.add(top.length);topActions.set(top.length,'popup:SAID');
        top.push([pad(IND),...(labelWidth?[text('SAID'.padEnd(labelWidth),'dim')]:[]),
          ...cut([text(clean(model.said.at)+' ','dim'),text(said,'loc_repo'),...(asked?[text(' ← '+asked,'dim')]:[])],inner-IND-labelWidth)]);
      }
      if(tidy&&!asking){
        // 11-16: a notice of something that ended well (`tidy_quiet`) is one or two dim rows without `⚠`; what
        // leaves the person something to do keeps the caution look on up to three rows.
        const quiet=model.tidy_quiet===true,key=quiet?'dim':'lvl_y',most=quiet?2:3;
        const rows=[];narrow(()=>wrap(quiet?line(tidy,key):line('⚠ '+tidy,key),most+1,undefined,rows));
        const kept=rows.slice(0,most);
        if(rows.length>kept.length){const last=kept.length-1,fit=clip(kept[last],inner-IND-1);kept[last]=[...fit.parts,text('…',key)];}
        top.push(...kept.map(r=>[pad(IND),...r]));
      }
      // 12-01 (panel tabs): the tab row, `작업 │ 소통 2 │ 기록`, under NOW; the count after `소통` is the requests this session has to answer
      // (none: no number). A press on a name shows that tab.
      // 12-02: `작업 4 │ 소통 2 │ 기록`, the work tab's routes after `작업` (its press reaches the number); short of cells that count goes first.
      // 12-02 (the person: "작업 요청 기록 탭이 좀 더 누르고 싶게"; the mixed form): no tab is dim, the shown one bold; the count to answer
      // in the question's rose, bold, whichever tab shows; a green `•` after `소통` while messages came since the person's last input
      // (`messages_new`; short of cells it goes after the work count, the count to answer stays). The row under it, the empty row before, is
      // a rule as long as the tab row: `━` under the shown tab's press cells, the frame's `─` under the rest; still one of the empty rows
      // (`spacers`, the first to go), and a press on it is the tab row's.
      // 12-14: the records tab carries the same green `•` while memories were saved since the person's
      // last input (`memory_new`, the backend value the mixed form deferred); short of cells the records
      // dot goes before the requests dot, after the work count, the count to answer always stays.
      // 12-16 (the person: "요청 탭의 이름도 고치는게 좋겠어", then 「탭 이름 「소통」 (권장)」): the second tab is `소통` (English `Talk`, never
      // `PEERS`' word); after its count to answer, `⇄N` in the request zone's hue counts the discussions still open (`소통 2 ⇄1 •`). Short of
      // cells it goes after both dots; the count to answer still stays. (12-16: the work tab's `⇄N`, the direction checks still open, goes
      // before any of them: the review of #2530.)
      if(view.tabs){
        const words=[t('tab_work','작업'),t('tab_requests','소통'),t('tab_records','기록')],plain=model.no_color===true||cfg.theme==='mono';
        const tabRow=(work,dots,talk,waiting)=>{const parts=[pad(IND)],spans=[];let at=IND;
          TABS.forEach((name,i)=>{
            if(i){parts.push(text(' │ ','dim'));at+=3;}
            const owed=i===1?view.owed:0,talking=i===1?talk:i===0?waiting:0;
            const look={...text(words[i]+(i===0&&work?' '+work:'')+(owed||talking?' ':''),'loc_repo'),...(name===view.tab?{bold:true}:{dim:false})};
            const word=[look,...(owed?[{...text(String(owed),'g_blocked'),role:'accent',bold:true,dim:false},...(talking?[text(' ')]:[])]:[]),
              ...(talking?[{...text('⇄'+talking,'zone_request'),dim:false}]:[]),
              ...((i===1&&dots.req)||(i===2&&dots.rec)?[{...text('•','lvl_g'),dim:false,bold:plain}]:[])],w=word.reduce((n,p)=>n+measure(p.text),0);
            spans.push({left:Math.max(0,at-1),right:at+w,action:'tab:'+name});parts.push(...word);at+=w;
          });
          return {parts,spans,at};};
        const dots={req:model.messages_new>0,rec:model.memory_new>0},talk=view.talking||0,waiting=view.asking||0;
        // (12-16: the work tab's `⇄N` is the first to go, so the row stands as it stood before it came.)
        let made=tabRow(view.work,dots,talk,waiting);
        if(made.at>inner&&waiting)made=tabRow(view.work,dots,talk,0);
        if(made.at>inner&&view.work)made=tabRow(0,dots,talk,0);
        if(made.at>inner&&dots.rec)made=tabRow(0,{req:dots.req,rec:false},talk,0);
        if(made.at>inner&&(dots.req||dots.rec))made=tabRow(0,{req:false,rec:false},talk,0);
        if(made.at>inner&&talk)made=tabRow(0,{req:false,rec:false},0,0);
        const spans=made.spans.map(s=>({...s,right:Math.min(s.right,inner-1)})).filter(s=>s.left<inner),shown=spans.find(s=>s.action==='tab:'+view.tab);
        const end=Math.min(inner,made.at+1),l=shown?shown.left:end,r=shown?shown.right+1:end;
        // 12-22 (the person: "NOW와 작업|소통|기록 쪽에 한칸 간격 두고"): one empty row parts the head from the tab row; in a low window it is
        // the first of the frame's rows to go (`keepTabGap`), so nothing else there gives a row for it.
        // (A window with no title and no NOW has none: nothing separate stands under MODEL there.)
        if(tabGap&&(title||now)){tabGapAt=top.length;top.push([]);}
        topActions.set(top.length,spans);top.push(cut(made.parts,inner));
        spacers.add(top.length);topActions.set(top.length,spans);
        top.push([{...text('─'.repeat(l),'dim'),role:'frame'},{...text('━'.repeat(r-l),'loc_repo'),dim:false},{...text('─'.repeat(end-r),'dim'),role:'frame'}].filter(p=>p.text));
      }
      // One empty row parts the metadata from the content below it (a session with no content has none).
      else if(content){spacers.add(top.length);top.push([]);}
    }else{
      // The bottom layout has few rows: the metadata row (or rows) first, then one
      // content row; the row break parts them (no rule).
      const first=joined([repo,selected,contextParts]);
      // The two buttons at the first row's right end, `STATUS +N ›  BACKLOG +N ›` (the counts give way first, then the words; then the row is cut).
      // A press on a button opens its popup; on the rest of the row, the status popup. (`topActions` carries the spans.)
      const atEnd=row=>{
        const docs=[['STATUS',statusDoc],['BACKLOG',backlogDoc]].filter(([,d])=>d);
        if(!docs.length)return row;
        const place=(lead,stage)=>{
          const parts=[],spans=[];let used=size(lead);
          docs.forEach(([name,d],i)=>{const b=listButton(d,stage),gap=i?[text('  ')]:[];parts.push(...gap,...b);used+=size(gap);spans.push({name,left:used,width:size(b)});used+=size(b);});
          return {parts,spans,used:size(parts)};
        };
        for(const stage of [0,1]){
          const made=place([],stage);
          if(size(row)+1+made.used<=inner){
            const start=inner-made.used;
            topActions.set(0,made.spans.map((sp,i)=>({left:i?start+sp.left-0:0,right:i===made.spans.length-1?inner-1:start+made.spans[i+1].left-1,action:'popup:'+sp.name})));
            return [...row,pad(inner-size(row)-made.used),...made.parts];
          }
        }
        const made=place([],1);
        if(made.used>=inner)return row;
        const room=Math.max(1,inner-made.used-1),keep=Math.min(size(row),room);
        topActions.set(0,made.spans.map((sp,i)=>({left:i?inner-made.used+sp.left:0,right:i===made.spans.length-1?inner-1:inner-made.used+made.spans[i+1].left-1,action:'popup:'+sp.name})));
        return [...cut(row,room),pad(Math.max(1,inner-keep-made.used)),...made.parts];
      };
      if(size(first)<=inner){top.push(atEnd(first));mark(0,'head',...(contextParts.length?['context']:[]));}
      else{put(top,joined([repo,selected]),1);top[0]=atEnd(top[0]);mark(0,'head');const from=top.length;put(top,contextParts,1);mark(from,'context');}
      // Running jobs join that row when they fit; otherwise they take a row (below Git) that can give way.
      const joinJobs=jobs.length&&size(top.at(-1))+3+size(jobs)<=inner;
      if(joinJobs){top[top.length-1]=joined([top.at(-1),jobs]);mark(top.length-1,'jobs');}
      putGit();
      {const peerParts=peerRow(inner-6);if(peerParts.length){optional.add(top.length);top.push([text('PEERS ','dim'),...peerParts]);}}
      if(jobs.length&&!joinJobs){optional.add(top.length);jobRows.add(top.length);top.push(cut(jobs,inner));mark(top.length-1,'jobs');}
      // The repo's open work gives way with the running jobs.
      if(work.length){optional.add(top.length);top.push(cut(work,inner));}
      if(model.warning)top.push(line(model.warning,'lvl_r'));
      if(tidy&&!asking){
        const quiet=model.tidy_quiet===true,key=quiet?'dim':'lvl_y';
        const rows=[];wrap(quiet?line(tidy,key):line('⚠ '+tidy,key),2,undefined,rows);
        const kept=rows.slice(0,1);
        if(rows.length>kept.length){const fit=clip(kept[0],inner-1);kept[0]=[...fit.parts,text('…',key)];}
        top.push(...kept);
      }
      if(title||now){
        // Title and NOW share what the answer wait leaves: each keeps at least half of it.
        const nowParts=now?[text('NOW ','dim'),text(now,nowKey)]:[],titleParts=title?line(title,'loc_repo'):[];
        // A press on the NOW row opens the NOW popup (12-18: no `›` at its end).
        const avail=inner-(title&&now?3:0),
          titleRoom=title&&now?Math.max(Math.min(size(titleParts),Math.floor(avail/2)),avail-size(nowParts)):avail;
        if(now)topActions.set(top.length,'popup:NOW');
        top.push(cut(joined([cut(titleParts,Math.max(1,titleRoom)),cut(nowParts,Math.max(1,avail-(title?Math.min(size(titleParts),titleRoom):0)))]),inner));
      }
    }
    const rows=height-2;
    // 11-15 (popup design E): under the head, one section per kind of work, each its head row and
    // its few rows. The head has one form for every section: the count (where it has one), the name
    // tag in dark gray upper case, the counts by state, and a thin rule (12-18: no `›` at its end,
    // where a press opens the section's popup -- Fleet's own table, whole). A press on the head or on any row of a section
    // opens it there; nothing opens in place. The rows are the table's own columns, picked.
    const sectionHead=(count,name,after=[],rights=[[]],arrow=true,faint=false,alts=[])=>{
      const lead=[...count,...(count.length?[text(' ')]:[]),faint?text(name,'dim'):{...text(name,'dim'),role:'title'}];
      const close=[];   // 12-18: no `›` ends a head a press opens (the press stays)
      for(const a of [after,...alts,[]])for(const r of rights){
        const head=[...lead,...(a.length?[text(' '),...a]:[])],tail=[...(r.length?[text(' '),...r]:[]),...close];
        const rest=inner-size(head)-size(tail);
        // 11-22: beside the native area a section's head has no rule: its name and count, then the `›` at the right end.
        if(rest>=2&&!side)return [...head,text(' '),{...text('─'.repeat(rest-1),'dim'),role:'messages'},...tail];
        if(rest>=0)return [...head,pad(rest),...tail];
      }
      return cut(lead,inner);
    };
    // QUESTIONS (11-15, popup design A): the answer wait's count leads the name (`3 QUESTIONS`, the
    // `◑답 대기 N` row merged into it), then the answers on their way (one line each), the questions
    // waiting here (one row each, three at most; 11-28) and, for a wait answered elsewhere, where (#1633).
    // Ctrl+] or a press opens the question popup: a press on a sent line or a wait's row on that one (11-28).
    const waitCount=(()=>{const m=/(\S+)\s*$/u.exec(clean(model.wait||'').trim());return model.wait&&m?m[1]:'';})();
    const sentSource=typeof sent==='function'?sent()||[]:[];
    // A row a press opens on its own question (`open`, the editor's `id@revision`) carries that action.
    const opens=(row,open)=>open?Object.assign(row,{action:'question:'+open}):row;
    const sentAt=()=>sentSource.map(row=>opens(cut(row,inner),row.open));
    const sentRows=sentAt();
    const questionCount=waitCount||(summary?String(summary.count):'');
    const asked=!!(summary||sentRows.length||model.wait||guide);
    let titles=3,keepGuide=true,keepSent=true;
    // 11-15 (the person: "빨간 틴트 안에 다시 검은 틴트는 못생겼는데" / "그냥 질문은 글자 자체를 붉은 색으로"): what waits for
    // an answer here reads apart by its letters alone, on no ground of their own. 11-28 (the person: "선지는 미리 보기를
    // 날리고 대기중인 선지는 구분이 좀 되게끔 (앞에 답 대기를 붉은 색으로 쓴다던지해서 답 보냄과 표현 일관성을 맞추되 구분이
    // 되게끔)"): each wait is one row in the sent line's form, `◑ 답 대기 · <its first line>`: the word in the answer
    // wait's red (`accent`), the ` · ` dim, the words in the body color (no weight, never red); its choices are the
    // popup's alone. Three rows at most; the hidden count (`↓ 2 more`, `↓2` where that does not fit) stands on the box's
    // lower border. 11-30 (the person: "그 답 대기에 답하기는 그냥 옆에 뜨게끔 하고 … 두줄로 늘릴건 아닌것 같다. 그렇다고 바운더리에 걸치면 어떤
    // 질문에 답하는건지 모르니까. 그냥 같은줄 우측에 짧게 붙여놔. 추가 질문 개수 표시는 바운더리에 하고"): the first shown wait that can be answered here
    // ends in `↵ 답하기` (rose), and `Ctrl+]` opens that question. Short of cells the words are cut (`…`) and the action shortens to `↵`.
    // The word `◑ 답 대기` stays. Short of rows the extra rows go first (the third, the second); the first row stays to the last. Eight
    // colors keep the red; mono and NO_COLOR the weight (and the words differ). A wait answered elsewhere and the guide
    // line are never red: what is red is what a press answers now.
    const here=!!summary&&summary.answerable===true;
    const red=part=>({...part,...(styles.g_blocked||{}),role:'accent',dim:false,bold:part.bold===true||model.no_color===true});
    // 11-16 (the person: "G1에서 질문 바운더리만 붉게 하고, 내용은 흰색으로 해"): inside the box the words are in the body color.
    const body=part=>part.role==='question-markdown'?part:
      {...part,...(styles.loc_repo||{}),role:'',dim:false,bold:part.bold===true};
    // `↵ 답하기` (the action's first word: `↵ answer · Ctrl+]` is the popup's and the keys' own).
    const answerWord=()=>({...text(t('answer_action','↵ answer · Ctrl+]').split(' · ')[0],'g_blocked'),role:'accent'});
    const ANSWER_TEXT_MIN=6;
    // 11-15 (the person: "대기 중인건 점멸을 시키자" / "질문만"): the red of what waits for the answer blinks: the word
    // of a question answered here (11-16: inside the box the box carries the blink, the letters stand still), and for
    // one answered elsewhere the guide line's count (in the wait's red). The sent answers' lines never blink.
    // (One not answered here: its `◑` alone in the red, blinking, its word dim, as before.)
    const waitRow=(w,asking)=>{
      const word=red(text('◑ '+w.word,'g_blocked')),mark=blinking(red(text('◑','g_blocked')));
      const boxed=boxedQuestions(),lead=w.answerable?[boxed?word:blinking(word)]:[mark,text(' '+w.word,'dim')];
      const joint=[text(' · ','dim')],all=P(w.line).map(part=>body({...part,text:clean(part.text)})),act=asking?[answerWord()]:[];
      const room=inner-size(lead)-size(joint),beside=room-size(act)-1;
      if(asking&&beside<ANSWER_TEXT_MIN&&size(all)>beside)act[0].text='↵';
      const hasTitle=parts=>parts.some(part=>part.text!=='…'&&clean(part.text).trim());
      const titleWithAction=asking?cut(all,Math.max(0,room-size(act)-1)):[];
      if(hasTitle(titleWithAction)){
        const row=[...lead,...joint,...titleWithAction],tail=boxed?act:act.map(blinking);
        return Object.assign([...row,pad(inner-size(row)-size(tail)),...tail],{answerTarget:w.open});
      }
      const words=cut(all,Math.max(0,room));
      return hasTitle(words)?[...lead,...joint,...words]:cut(lead,inner);
    };
    const hiddenWaits=()=>summary?Math.max(0,(summary.waits||[]).length-Math.min((summary.waits||[]).length,Math.max(1,titles))):0;
    const waitRows=()=>{
      const waits=summary.waits||[],shown=waits.slice(0,Math.max(1,titles)),asking=shown.findIndex(w=>w.answerable);
      return shown.map((w,i)=>opens(waitRow(w,i===asking),w.open));
    };
    const guideRow=()=>{const m=/^(\d+)(.*)$/su.exec(guide);
      return cut(m?[blinking(red(text(m[1],'g_blocked'))),text(m[2],'dim')]:[text(guide,'dim')],inner);};
    const questionRows=()=>[...(keepSent?sentAt():[]),
      ...(summary?waitRows():[]),
      ...(guide&&keepGuide?[guideRow()]:[])];
    // ROUTE (restored 11-15 from v4.36.4, the user's correction: "라우트도 비슷한 방식으로 팝업으로 뜨게"
    // asked for a popup on a press, not for the box to go): the route box as the person shaped it
    // (spec rules 23, 24, 25, 34, 36, 38, 43, 48, 57), drawn by the same code. A press on any of its
    // rows opens the route popup with that route unfolded, on its top border the route popup, on a
    // request row the MESSAGES popup; nothing opens in place any more.
    const routeLine=['time','model'].includes(cfg.route_line)?cfg.route_line:'time';
    // Routes: the current ones the statusline counts, one row each, then the finished results
    // the producer keeps after them (12-18: every one its retention rule keeps, whether or not
    // anything still runs): the newest two stand as rows and the rest fold into one `+N` button
    // (below), its failed count among the folded.
    const countedRoutes=routes.slice(0,Math.max(0,model.route_count??routes.length));
    const finishedRoutes=routes.slice(countedRoutes.length).filter(r=>r&&r.state==='done'&&r.outcome);
    // 12-24: where this window has goals, the route boxes stand under each goal with that goal's own routes (`goalIn`: a route's place among
    // the headings, the last for one under no goal), so a goal keeps its own newest two results.
    const goals=view.goals||{mine:[],still:[]},grouped=anyGoal(goals),goalIn=item=>grouped?goalAt(goals,item):0;
    const goalPlaces=Array.from({length:goals.mine.length+1+goals.still.length},(_x,at)=>at);
    const newestTwo=new Set(goalPlaces.flatMap(at=>finishedRoutes.filter(r=>goalIn(r)===at).slice(0,2)));
    const shown=[...countedRoutes,...finishedRoutes.filter(r=>newestTwo.has(r))];
    const finishedMore=finishedRoutes.filter(r=>!newestTwo.has(r));
    const resultButton=r=>r&&r.state==='done'&&r.outcome?[buttonPart('✕')]:[];
    // The whole count is the producer's. Spec rule 23: every current route gets a
    // row; a count the producer did not send rows for shows only in the box's lower border.
    const total=Number.isInteger(model.route_total)&&model.route_total>=countedRoutes.length?model.route_total:countedRoutes.length;
    const listed=shown,unsent=countedRoutes.length?total-countedRoutes.length:0;
    // Requests this session sent (→) or received (←): lines in the route box after the routes
    // (R27); each opens in place by its own key and reads whole on its own page.
    const requestList=Array.isArray(model.requests)?model.requests.filter(q=>q&&typeof q.id==='string'):[];
    // 11-30 (the person: "request 기록이 지금 여기서만 봐도 과하게 늘어지고 있어 … 너무 많으면 +로 그냥 접던지"): the request zone shows three
    // requests at most, in this order: the ones this session has to answer (a received one still open), then the ones that just
    // brought news (a sent one answered, refused or withdrawn in the last 15 minutes: the backend's `news`), then the rest as the backend
    // lists them. The others count as `+N` on the zone's rule or lower border, a press opens MESSAGES.
    // (12-01, panel tabs: the requests tab keeps them all; 12-02: the work tab shows none.)
    const requestPriority=q=>owedRequest(q)?0:q.side==='out'&&q.news===true?1:2;
    const requestOrder=[...requestList].sort((a,b)=>requestPriority(a)-requestPriority(b));
    const requestShown=requestOrder.slice(0,view.requestKeep),requestHidden=requestOrder.length-requestShown.length;
    // Under the route (`side:false`) a unit a worker called is a row of its own under its caller's, in the same columns: it is a
    // route-shaped row (its title two cells in, its kind, its time) that no count of routes holds. Its cells count in the columns' widths.
    const workersAll=r=>Array.isArray(r.workers_live)?r.workers_live.filter(w=>w&&typeof w==='object').slice(0,8):[];
    const walkCalled=(items,depth)=>(Array.isArray(items)?items:[]).filter(c=>c&&typeof c==='object').slice(0,8).flatMap(c=>[[c,depth],...walkCalled(c.called,depth+1)]);
    const flatCalled=r=>[...walkCalled(r.called,0),...workersAll(r).flatMap(w=>walkCalled(w.called,0))];
    const calledBottom=new Map(listed.map(r=>[r,side?[]:flatCalled(r).filter(([c])=>clean(c.unit_word||'').trim()).map(([c,depth])=>({
      title:c.title||'',kind:c.kind,paint:c.paint||{},elapsed:c.elapsed,unit_route:true,called:true,unit_word:c.unit_word,kind_word:c.kind_word,
      kind_field:c.kind_field,indent:2+2*depth,shape:''}))]));
    const calledAll=[...calledBottom.values()].flat();
    const indentOf=r=>r.indent||0;
    const titleCols=x=>[...(indentOf(x)?[text(' '.repeat(indentOf(x)))]:[]),...titleOf(x,'')];
    // The columns of a set of rows: the width of one cell of each, and of the time. The routes' columns are the routes' alone;
    // the called rows' are counted only in the set bottomLayout tries them in.
    const columnsOf=set=>({set,elapsed:Math.max(0,...set.map(r=>measure(r.elapsed||''))),width:pick=>Math.max(0,...set.map(r=>size(pick(r))))});
    const routeCols=columnsOf(listed);
    // Under the route (`side:false`) a unit route's worker is its unit: the unit's short name leads the doer column, dim as a role word.
    // The column is as wide as the routes' harness, model and effort. A unit's name is counted only where every route of the box is a
    // unit route (so no other route's row changes); beside any other route the name stands in the column's cells if they hold it
    // (bottomLayout, doerCell), never in the title's.
    const owner=(r,named=true)=>{const p=leadPaint(r),u=named&&r.unit_route===true?clean(r.unit_word||'').trim():'';
      return [...(u?[text(u,'dim'),text(' ')]:[]),p.harness,p.model_text&&text(' '),p.model_text,p.effort&&text(' '),p.effort].filter(Boolean);};
    // A route whose record names its kind: its stage stands in the kind column, never as
    // the older `execute ✕ 2/3` step text (that stays for a record that names no kind).
    const shaped=r=>{const shape=String(r.shape||'');return shape==='one-shot-owner'||!!shape&&shape!=='unknown'&&(!/^staged/.test(shape)||Array.isArray(r.stages)&&r.stages.length>0);};
    const third=r=>r.step&&!shaped(r)?[text(r.step)]:[];
    // 11-16 (the person: "staged stage 펼쳤을떄 stage 이름은 좀 눈에 띄게 ... fleet 처럼"): a stage's name in the expanded rows
    // (a live worker's stage row, the kind row's stage) wears the color Fleet gives that stage of its route (the backend's
    // `key`/`stage_key`: Fleet's `route_stage_key`, one table for both screens); mono, eight colors and NO_COLOR read as before.
    const stageInk=key=>key&&model.no_color!==true&&cfg.theme!=='mono'&&(model.colors??256)>=256?key:'loc_repo';
    // 11-17 (route row 5): a stage's mark. The one thing that blinks in a route with a stage line is the current stage's
    // name (Fleet's beat: lit in its color, dark in the off color), so the `●` after it is gone; `✓` and `✕` stay.
    const markOf=stage=>stage.mark==='✓'?text('✓','lvl_g'):stage.mark==='✕'?text('✕','g_dead'):null;
    const stageName=(stage,key)=>stage.mark==='●'?{...text(clean(stage.name||'·'),beat?key:'g_work_off'),beat:true}:text(clean(stage.name||'·'),key);
    const stageCell=(stage,key)=>[stageName(stage,key),...(markOf(stage)?[text(' '),markOf(stage)]:[])];
    // The kind word leads a route, the one bold word of its first line (the body color, never dim, in mono and NO_COLOR too);
    // its intensity follows in dim brackets. Nothing else goes in the brackets.
    // 11-18 (route kind color; the person: "code, lab 같은 라우트 유형에 컬러를 넣어줘" / "강도도 컬러를 넣어주자"): the kind word wears
    // its field's hue (the backend's `kind_field`: one of five; an older route that records none, its own kind's name when that is
    // a field's), and its bracket the same hue stepped by weight (quick dim, standard plain, strong and beyond bold). Where no
    // hue is shown (mono, NO_COLOR, under 256 colors) or the route has no field, both read as they did.
    const hued=model.no_color!==true&&cfg.theme!=='mono'&&(model.colors??256)>=256;
    const FIELDS=['code','lab','design','docs','research'],WEIGHT={quick:'q',light:'q',standard:'s',strong:'b',thorough:'b',adversarial:'b'};
    const kindField=(r,name)=>{
      const word=clean(name).trim(),own=word===clean(r.kind_word||'').trim();
      const field=own?clean(r.kind_field||'').trim():['code','lab','design','research'].includes(word)&&!clean(r.field||r.kind_field||'').trim()?word:'';
      return hued&&FIELDS.includes(field)&&styles['kind_'+field]?field:'';
    };
    const kindText=(word,field='')=>field?{...text(clean(word),'kind_'+field),bold:true,dim:false}:{text:clean(word),foreground:null,bold:true,dim:false};
    const bracket=(word,field='',inten='')=>field?{...text('('+word+')','kind'+(WEIGHT[String(inten||word).trim().toLowerCase()]||'s')+'_'+field),role:'kind'}:text('('+word+')','dim');
    const framed=r=>String(r.shape||'')==='framed';
    // A direct route's word stands for its intensity when the record names none (the backend sends it in the screen language).
    const intensityRaw=r=>{
      const word=clean(r.intensity||'').trim();
      if(word||framed(r))return word;
      const shape=clean(r.shape||'').trim(),stages=Array.isArray(r.stages)?r.stages:[];
      return shape&&!/^(staged|one-shot-owner|unknown)/.test(shape)&&!stages.length?shape:'';
    };
    // 11-17 (route zones): in the `direct` zone the zone's own name says it, so `(direct)` (the word the record or its shape
    // gives) is left out of the line; a real intensity (`quick`) stays.
    // 11-19 (the person, in order: "code안에 어떤것인지 의미를 알려주는게 좋지 않아?" / "code(unit) 이렇게 쓰는건 이상한가?" / "근데 강도랑은 좀
    // 다르잖아. 어쨌든 전체 절차를 다 밟는 정식 라우트냐 아니면 한가지 일만 수행하는 건지" / "unit, one-shot, staged을 괄호로 넣어야하나 싶은데" /
    // "unit도 어떤 모델을 부르냐에 따라서 강도는 정해질 수 있는 거잖아" / "강도도 표기해 항상" / "unit과 one-shot의 의미가 딱 들으면 잘 구분이 되나?
    // staged도 그 framed랑 함께 잘 표현이 되는 단어인가? 전반적으로 전향적 검토가 필요해" / "team도 괜찮은데?"): two axes. The bracket of a route in
    // the `dispatch` zone holds its FORM (`kind_form`, the backend's one word for it, read as who makes the work: `unit` one unit called, `solo` the
    // owner alone doing the whole procedure, `team` the owner and a worker for each stage; English in every language; `direct` has no bracket)
    // and its INTENSITY after a `·` (`code(team·standard)`), always, whatever the form. (The commands still say `--shape solo|staged`: `staged` is `team`.)
    // Colour and weight follow the intensity (`kind{q,s,b}_<field>`; no field: a dim
    // bracket), also when the tail is folded away. A route of another shape (a frame, an older record) keeps its intensity bracket alone, an
    // older unit route that records no field keeps its bare `unit`, a `direct` route has no form, and a unit a worker called (`called`)
    // is a row under its caller's with no bracket.
    // 11-20 (the person: "unit에는 강도를 표시안하는게 맞겠네", after "solo라도 strong은 가능하잖아. unit이어도 마찬가지고": a unit does one
    // thing and has no procedure, so its intensity means nothing): a unit route's bracket is its form alone, `code(unit)`, whatever intensity
    // the record keeps (the payload still carries it; only this drawing leaves it out). The bracket's color is the one a form-only bracket
    // has (the field's hue at the plain weight; dim with no field hue): the weight steps belong to an intensity, so a unit is not dim (that
    // would still read as `quick`) and not bold. No other form's bracket changes.
    const intensityOf=r=>{
      if(r.unit_route===true)return '';
      const word=intensityRaw(r);
      return r.zone==='direct'&&(/^direct$/i.test(word)||word===clean(r.shape||'').trim())?'':word;
    };
    const formOf=r=>r.zone==='direct'||r.called===true?'':clean(r.kind_form||'').trim();
    const bracketWord=(r,tail=true)=>{const form=formOf(r),inten=intensityOf(r);return form?form+(tail&&inten?'·'+inten:''):inten;};
    const kindHead=(r,tail=true)=>{const word=clean(r.kind_word||'').trim(),b=bracketWord(r,tail);
      const field=kindField(r,word);
      return word?[kindText(word,field),...(b?[bracket(b,field,intensityOf(r))]:[])]:[];};
    // Spec rule 34 (d): the bottom layout's route row names its kind too: `code(team·standard) · 3/7: execute` (`staged` is never written before the position), a route with no stage line reads `lab(solo·quick)`; the intensity goes
    // first short of cells (`code(team) · 3/7: execute`), then the kind, then `staged 3/7: execute`, then `3/7: execute`.
    function kindCell(r){
      const cell=shapeCell(r),head=kindHead(r),bare=kindHead(r,false);
      if(!head.length)return cell&&{...cell,kind:cell.full,bare:cell.full};
      if(!cell)return {full:[],short:[],kind:head,bare};
      const rest=cell.full;
      return {...cell,kind:[...head,text(' · ','dim'),...rest],bare:[...bare,text(' · ','dim'),...rest]};
    }
    // 11-17 (route row 5): every route with a stage list reads its stage line, whatever its shape: the shape's own word
    // (`staged`, `map-reduce`, `transactional-owner`; none when the record names none), the position, the stage's name.
    // A frame route has no stage line (its legs hang under it), and a route its owner does alone (one stage) has none.
    // The word before a stage line's position: never `staged` (the route's form is `team` in the bracket, or the line has no bracket; 11-19:
    // `code(team·standard) · 3/6: execute`), another shape's own word (`map-reduce`) as before.
    const stageLead=r=>stageLeadOf(r);
    const stageLined=stageLinedOf;
    function shapeCell(r){
      const shape=String(r.shape||''),stages=Array.isArray(r.stages)?r.stages:[];
      const current=stages.findIndex(stage=>stage.current||stage.mark==='✕'),next=stages.findIndex(stage=>stage.mark!=='✓');
      if(stageLined(r)){
        const at=current>=0?current:next>=0?next:stages.length-1,position=(at+1)+'/'+stages.length,word=stageLead(r);
        const stage=stageCell(stages[at],'loc_repo');
        return {full:[text((word?word+' ':'')+position+': ','dim'),...stage],short:[text(position+': ','dim'),...stage]};
      }
      return r.step&&!shape?{full:[text(r.step)],short:[text(r.step)]}:null;
    }
    // Which of the kind column's forms the bottom rows keep, the same for every row: the kind with its stage word first, then
    // the stage word alone; the title keeps ten cells (or its whole width) through both. Short of that the rows keep the
    // earlier columns (title, owner, context, then the stage). 11-18: the command column (`>_ Bash`) is gone, as it is
    // beside the native area: a route reads its harness, model and context number, and its NOW on the row under it.
    const planBottom=(ow,gw,C)=>{
      const kinds=C.set.map(kindCell);
      const widths=Object.fromEntries(['kind','bare','full','short'].map(level=>[level,Math.max(0,...kinds.map(k=>k?size(k[level]):0))]));
      const longest=C.width(titleCols),avail=inner-(2+3+ow+3+gw+1+C.elapsed);
      const order=widths.kind>widths.full?['kind',...(widths.bare<widths.kind&&widths.bare>widths.full?['bare']:[]),'full','short']:['full','short'];
      for(const level of order){
        if(!widths[level])break;
        const room=avail-(3+widths[level]);
        if(room>=Math.min(longest,10))return {level,width:widths[level],title:Math.min(longest,room),kinds,top:level===order[0]};
      }
      // No stage form fits: `folded` shares the title and the stage text by these two widths, made once for the box (each row measured every route again).
      return {level:'',longest,stage:C.width(third)};
    };
    // The bottom rows' columns are one set for the box. The doer column is as wide as the routes' harness, model and effort (a
    // unit's name counted only where every route of the box is a unit route). Where a unit route is drawn among other routes its
    // name stands in front of its doer cell when the column holds it (see doerCell), and the column is widened to the whole named
    // cell only where that changes nothing else in the box: the same stage form, the same title width (so beside a stage cell with
    // room to spare), and only from the richest stage form the box can have (the first of the order), so a width that widens it
    // widens it at every wider width; widened or not, every row's columns stand at the same cells and no row lends another its cells.
    // 11-19 (review of #1742): a unit a worker called never takes from its caller's row. The columns and the stage form are the
    // routes' alone (`routeCols`: the box as it stands with no called unit); the called rows are drawn into them (the title cut
    // with `…` and empty where no cells are left, the worker cell folded in the narrow worker line's order). Only where the
    // columns grown by the called rows leave every route row reading the same, letter for letter (as it reads in the routes'
    // own), the box takes those wider columns, as it takes the widened named column above, and as that one only from the richest stage
    // form the box can have (`plan.top`; 11-19 review N1: else the columns widen and narrow again as the window is widened).
    let bottomSet;
    const layoutOf=C=>{
      const gw=C.width(x=>leadPaint(x).gauge5||[]),named=C.width(x=>doerCell(x,Infinity)),
        base=listed.every(y=>y.unit_route===true)?named:C.width(x=>owner(x,false)),plan=planBottom(base,gw,C);
      if(named>base&&plan.level&&plan.top){const wide=planBottom(named,gw,C);if(wide.level===plan.level&&wide.title===plan.title)return {ow:named,gw,plan:wide,C};}
      return {ow:base,gw,plan,C};
    };
    const bottomLayout=()=>{
      if(bottomSet)return bottomSet;
      const own=layoutOf(routeCols);
      if(!calledAll.length)return bottomSet=own;
      const grown=layoutOf(columnsOf([...listed,...calledAll])),letters=parts=>clean(parts.map(p=>p.text).join('')).replace(/\s+/g,' ').trim();
      return bottomSet=grown.plan.level===own.plan.level&&own.plan.top&&listed.every(r=>letters(folded(r,own))===letters(folded(r,grown)))
        &&calledAll.every(c=>{folded(c,grown);return !clipped;})?grown:own;
    };
    // A unit route's doer cell in a column `width` wide: its name, then as much of the effort, harness and model as the column holds,
    // in the order the narrow worker line gives them up (effort, then harness, then model; the name stays last). A column that
    // holds not even the name gets the cell with no name.
    const doerCell=(r,width)=>{
      const unit=r.unit_route===true?clean(r.unit_word||'').trim():'',p=leadPaint(r);
      if(!unit)return owner(r);
      const H=p.harness?[p.harness]:[],M=p.model_text?[p.model_text]:[],F=p.effort?[p.effort]:[],keep=M.length?M:H;
      for(const parts of [[H,M,F],[H,M],[[],keep,[]],[[],[],[]]]){
        const rest=parts.filter(x=>x.length).flatMap((x,i)=>i?[text(' '),...x]:x),row=[text(unit,'dim'),...(rest.length?[text(' '),...rest]:[])];
        if(size(row)<=width)return row;
      }
      return owner(r,false);
    };
    let clipped=false;   // the last bottom row folded had its end cut away by the width
    function folded(r,laid){
      // 11-18: beside the native area the one-row form is the leader's; under it the row reads the owner, whose NOW stands under it.
      const p=side?r.paint||{}:leadPaint(r),ind=indentOf(r),lead=[...(ind?[text(' '.repeat(ind))]:[]),routeGlyph(r,p.harness),text(' ')];
      // 12-18: a finished result's one row ends in its ✕ button, after the time at the right end.
      const rbtn=resultButton(r),rtail=rbtn.length?[text(' '),...rbtn]:[],rbtnW=rtail.length?size(rtail):0;
      if(!side){
        const lay=laid||bottomLayout(),{ow,gw,plan}=lay,C=lay.C,calledRow=ind>0;
        // A called row is drawn into columns it did not make: its title is cut to what is left of the title's; its worker cell is the
        // unit's name with what the column holds, else the name cut (the name is what the cell is for).
        const calledCell=(c,width)=>{const cell=doerCell(c,width),unit=clean(c.unit_word||'').trim();
          return cell.length&&clean(cell[0].text)===unit?cell:fit([text(unit,'dim')],width);};
        const fit=(parts,room)=>calledRow&&room<1?[]:cut(parts,room),doer=calledRow?calledCell(r,ow):doerCell(r,ow);
        // The time of a called row is cut to the width the routes' times leave.
        const stamp=r.elapsed?calledRow&&measure(r.elapsed)>C.elapsed?fit([text(r.elapsed)],C.elapsed):[text(r.elapsed)]:[];
        // The title column is as wide as the routes' make it; a called row's two cells in are never wider than it (the bars stay).
        const avail=inner-(2+3+ow+3+gw+3+1+C.elapsed),titleWidth=plan.level?plan.title:Math.min(plan.longest,Math.max(6,avail-plan.stage,Math.floor(avail/2)));
        const shift=calledRow?Math.min(ind,titleWidth):ind,row=calledRow?[text(' '.repeat(shift)),routeGlyph(r,p.harness),text(' ')]:lead;
        if(plan.level){
          const at=C.set.indexOf(r),kind=at>=0?plan.kinds[at]:kindCell(r),cell=kind?kind[plan.level]:[],name=fit(titleOf(r),plan.title-shift);
          const parts=[...row,...name,pad(plan.title-shift-size(name)),text(' │ '),...doer,pad(ow-size(doer)),text(' │ '),
            ...(p.gauge5||[]),pad(gw-size(p.gauge5||[])),text(' │ '),...cell];
          const end=[...(stamp.length?[text(' '),...stamp]:[]),...(r.retry_at?[text(' 재개 '+clean(r.retry_at),'dim')]:[]),...rtail],left=cut(parts,inner-size(end));clipped=size(parts)>inner-size(end);
          return [...left,pad(inner-size(left)-size(end)),...end];
        }
        // The title gives way first, but keeps half of what the stage column would take.
        const name=fit(titleOf(r),titleWidth-shift);
        const base=[...row,...name,pad(titleWidth-shift-size(name)),text(' │ '),...doer,pad(ow-size(doer)),text(' │ '),
          ...(p.gauge5||[]),pad(gw-size(p.gauge5||[]))];
        // The elapsed time keeps the right edge; the stage gives way first, whole (spec rule 30 (d)).
        const end=[...(stamp.length?[text(' '),...stamp]:[]),...(r.retry_at?[text(' 재개 '+clean(r.retry_at),'dim')]:[]),...rtail],whole=[...base,text(' │ '),...third(r)];
        const left=cut(third(r).length&&size(whole)<=inner-size(end)?whole:base,inner-size(end));clipped=size(base)>inner-size(end);
        return [...left,pad(inner-size(left)-size(end)),...end];
      }
      // As in leadRow(): the title gives way first, and each fixed value
      // (harness, model, context, time) shows whole or not at all.
      const H=p.harness?[p.harness]:[],M=p.model_text?[p.model_text]:[],C=p.ctx?[p.ctx]:[];
      const E=[...(routeCols.elapsed?[text(' '.repeat(routeCols.elapsed-measure(r.elapsed||''))+(r.elapsed||''))]:[]),...(r.retry_at?[text(' 재개 '+clean(r.retry_at),'dim')]:[])];
      const drops=routeLine==='model'?[[H,M,C],[H,M],[H],[]]:[[H,C,E],[H,E],[E],[]];
      const join=values=>values.filter(x=>x.length).flatMap((x,i)=>i?[text(' '),...x]:x);
      const right=drops.map(join).find(values=>!values.length||inner-2-size(values)-1>=4)||[];
      const room=inner-2-ind-size(right)-(right.length?1:0)-rbtnW,name=cut(titleOf(r),Math.max(1,room));
      return cut([...lead,...name,pad(inner-2-ind-size(name)-size(right)-rbtnW),...right,...rtail],inner);
    }
    // Spec rule 14: the route box is the one thin rounded box (11-15: the questions section has
    // none, its count and `◑` keep the question's rose). Strength of color tells the sections
    // apart: route plain, messages dim, all from the panel's own styles.
    // Spec rule 22: each line keeps its own role, so a shade colors it without a dim on top.
    // Spec rule 25: a route's state stays inside the route box. A failed current route
    // turns the box line to the failure color; a running one pulses `route N` (below).
    const failedRoute=!stale&&shown.some(r=>r.kind==='dead'&&r.state!=='done');
    const tone={route:failedRoute?{key:'g_dead',role:'route-dead'}:{key:'plain',role:'route'},messages:'dim'};
    const L=(v,k)=>typeof k==='object'?{...text(v,k.key),role:k.role,...(k.blink?{blink:true}:{})}:text(v,k);
    const box=4;
    // Box content is laid out at the box's inner width, so nothing is cut by the frame.
    const within=fn=>{inner-=box;try{return fn();}finally{inner+=box;}};
    // A title in the top border: whole words only, so `route N` (`N ROUTE`) shows whole or not at all.
    const titled=(label,limit,ellipsis)=>{
      if(size(label)<=limit)return label;
      if(ellipsis)return cut(label,limit);
      const all=label.map(p=>clean(p.text)).join(''),words=counted(all.split(' '));
      let keep='';
      for(const word of words){const next=keep?keep+' '+word:word;if(measure(next)>limit)break;keep=next;}
      const out=[];let left=keep.length;
      for(const p of label){const s=clean(p.text).slice(0,left);if(s)out.push({...p,text:s});left-=s.length;}
      return out;
    };
    // A note on the right of a border (the route box's hidden counts) shows whole or not at all.
    // 11-22: a box that a press on its top line opens (`arrow`) ends that line in `›` at the right end (`╭─ 3 QUESTIONS ───── ›─╮`), after a hidden count where it has one.
    // (12-18: the `›` is gone; the hidden count still stands after the title, the press stays.)
    // 11-27 (the eight marks; review of #1905): a note has a short form too (`short`, the hidden count's `↑2`): the whole note
    // (`↑ 2 more`) stands only where it fits and leaves the title as the short one leaves it, else the short one, so the count
    // never goes for want of cells and the title and the link stand where they stood.
    const boxTop=(label,key,{action,ellipsis=false,note=[],short=[],alt=[],arrow=false}={})=>{
      const room=Math.max(0,inner-2),mark=[];   // 12-18: no `›` ends the top line (the press stays)
      const tailOf=n=>n.length&&size(n)+3+(mark.length?2:0)<=room?[L(' ',key),...n,...(mark.length?[L(' ',key),...mark,L('─',key)]:[L(' ─',key)])]:mark.length?[L(' ',key),...mark,L('─',key)]:[];
      // A shorter form of the title (the route box's `REQUEST`, then its route count alone, never a count without its
      // name) stands where the whole one does not fit.
      const nameOf=tail=>{
        const fits=form=>form&&form.length&&size(form)<=room-size(tail)-3;
        let form=label;
        if(!fits(form)){const shorter=alt.find(fits);if(shorter)form=shorter;else if(alt.length)form=alt.filter(x=>x&&x.length).at(-1)||form;}
        return form.length&&room-size(tail)>=4?titled(form,room-size(tail)-3,ellipsis):[];
      };
      const words=parts=>parts.map(p=>p.text).join('');
      const whole=!short.length||note.length&&size(note)+3+(mark.length?2:0)<=room&&words(nameOf(tailOf(note)))===words(nameOf(tailOf(short)));
      const tail=tailOf(whole?note:short),name=nameOf(tail);
      const head=name.length?[L('─ ',key),...name,L(' ',key)]:[];
      return {parts:[L('╭',key),...head,L('─'.repeat(Math.max(0,room-size(head)-size(tail))),key),...tail,L('╮',key)],action};
    };
    // 11-27 (the eight marks): a hidden count reads `↑ 2 more` / `↓ 22 more`, so it is not read as Git's `↑2 ↓1`
    // on the REPO row; `boxTop`/`boxBottom` still show it whole or not at all.
    // (11-27, review of #1905: where `↑ 100 more` does not fit, `↑100` as before.) The QUESTIONS box's hidden waits stand on its lower border in this form too (11-30).
    const hiddenNote=(arrow,n)=>[text(arrow+' '+n+' more','loc_repo')],hiddenShort=(arrow,n)=>[text(arrow+n,'loc_repo')];
    const boxBottom=(key,note=[],action,short=[])=>{
      const room=Math.max(0,inner-2),shown=note.length&&size(note)+3<=room?note:short;
      const tail=shown.length&&size(shown)+3<=room?[L(' ',key),...shown,L(' ─',key)]:[];
      return {parts:[L('╰',key),L('─'.repeat(Math.max(0,room-size(tail))),key),...tail,L('╯',key)],action};
    };
    const boxRow=(item,key)=>{
      const fit=clip(item.parts||[],Math.max(0,inner-box));
      return {...item,parts:[L('│ ',key),...fit.parts,pad(inner-box-fit.used),L(' │',key)]};
    };
    // Beside the native area, known owners and workers share a right-aligned context column.
    // Frame legs and older rows without a recorded doer keep their separate context row.
    // The bottom layout and the compact form short of height keep their own columns.
    const treeOf=r=>side&&Array.isArray(r.workers_live);
    const leadPaint=r=>r.owner_paint&&typeof r.owner_paint==='object'?r.owner_paint:(r.paint||{});
    // A frame route has no owner yet: its two legs hang straight under the route (11-17, route row 5).
    // A unit route (one worker called with no owner) has no `owner` or `worker` role: the unit's short name stands in the
    // role word's place (same dim color, same column), and goes whole when the row has no room for it.
    const unitRoute=r=>r.unit_route===true;
    const unitName=r=>unitRoute(r)?clean(r.unit_word||'').trim():'';
    const leadRole=r=>unitRoute(r)?unitName(r):framed(r)&&treeOf(r)?'':r.owner_paint&&typeof r.owner_paint==='object'?'owner':r.role;
    const workersOf=r=>treeOf(r)?r.workers_live.filter(w=>w&&typeof w==='object').slice(0,8):[];
    // The one-row form's percent and time columns, shared by owners and their workers (rule 48 (c)).
    const allWorkers=listed.flatMap(r=>workersOf(r));
    const contexts=[...listed.map(r=>leadPaint(r).ctx),...allWorkers.map(w=>w.paint?.ctx)].filter(Boolean);
    const ctxWidth=Math.max(0,...contexts.map(c=>size([c])));
    const percentWidth=Math.max(3,...contexts.filter(c=>String(c.text).endsWith('%')).map(c=>size([c])));
    const timeWidth=Math.max(0,...allWorkers.map(w=>measure(w.elapsed||'')));   // (an owner has no time of its own: the route's stands on its first line)
    // A frame leg is `frame`, its alternative `alt`; any other stage worker is `worker`.
    const workerRole=w=>unitLabel?unitLabel:w.role==='frame'?(/alt/.test(String(w.stage||''))?'alt':'frame'):'worker';
    // 12-30 (the person: owner, worker and frame should name their harness the same way): one role column for all of them, so the harness
    // names of every route stand under each other. A route that names no role has none, and a unit route's is as wide as its unit's name.
    let roleWidth=0;
    const setRoles=r=>{unitLabel=unitName(r);
      const named=roled(leadRole(r))||workersOf(r).length>0&&!(unitRoute(r)&&!unitLabel);
      roleWidth=side&&named?unitLabel?measure(unitLabel):ROLE_CELLS:0;};
    const roleCell=role=>roleWidth?[text((roled(role)?role:'').padEnd(roleWidth),'dim'),text(' ')]:[];
    const rolePart=r=>roleCell(leadRole(r));
    // A unit a worker called (`called`: the backend's list, in the order they were called, each with the ones it called in turn) stands
    // on one row under its caller's row, two cells in (a called unit's own calls two more): its mark, the unit's short name in the
    // role word's dim, its harness, model and effort, and its time at the right edge. Short of cells the effort goes first, then the
    // harness, then the model; the name and the time stay. Only what runs now is listed. Short of rows these rows go first (`keepCalled`).
    let keepCalled=true;
    const calledOf=x=>x&&Array.isArray(x.called)?x.called.filter(c=>c&&typeof c==='object').slice(0,8):[];
    function calledRow(c,gap){
      const p=c.paint||{},name=clean(c.unit_word||'').trim();
      if(!name)return null;
      const head=[text(' '.repeat(gap)),routeGlyph({paint:p,kind:c.kind},p.harness),text(' '),text(name,'dim')];
      const H=p.harness?[p.harness]:[],M=p.model_text?[p.model_text]:[],F=p.effort?[p.effort]:[],keep=M.length?M:H;
      const E=c.elapsed?[text(clean(c.elapsed),'dim')]:[];
      for(const parts of [[H,M,F],[H,M],[[],keep,[]],[[],[],[]]]){
        const values=spaced(parts),body=[...head,...(values.length?[text(' '),...values]:[])];
        if(E.length?size(body)+1+size(E)<=inner:size(body)<=inner)return E.length?[...body,pad(inner-size(body)-size(E)),...E]:body;
      }
      return cut(head,inner);
    }
    const calledRows=(items,gap,depth=0)=>calledOf({called:items}).flatMap(c=>{const row=calledRow(c,gap+2*depth);return row?[row,...(depth<3?calledRows(c.called,gap,depth+1):[])]:[];});
    // The owner's own mark: it spins while it does the work itself, stands as a dim `●` while its workers run, and keeps the
    // route's state mark when nothing runs.
    const ownerGlyph=(r,supervising)=>live(r)?(supervising?text('●','dim'):{...routeGlyph(r,leadPaint(r).harness)}):routeGlyph(r);
    const withBare=(lead,bare)=>{lead.bare=bare;return lead;};   // (`bare`: the same lead without its role word, for a unit's name that does not fit)
    const ownerLead=(r,supervising)=>{const mark=ownerGlyph(r,supervising);return withBare([text('  '),mark,text(' '),...rolePart(r)],[text('  '),mark,text(' ')]);};
    function whoOf(lead,p,role,room=inner,shortModel=false){
      const value=x=>x?[x]:[];
      const H=value(p.harness),M=value(p.model_text),F=value(p.effort),keep=M.length?M:H;
      if(!roled(role)&&!H.length&&!M.length&&!F.length)return null;
      // A unit's name (in the role word's place) is the last word to stay: the effort goes first, then the harness, then the model, and
      // the name stands alone. Only where the name itself has no room does it go, whole (never cut in the middle), and the row is drawn
      // as a row with no name is.
      const named=!!unitLabel&&!!lead.bare,leads=named?[lead,lead.bare]:[lead];
      for(const head of leads)for(const parts of [[H,M,F],[H,M],[[],keep,[]],...(named&&head===lead?[[[],[],[]]]:[])]){
        const row=[...head,...spaced(parts)];
        if(size(row)<=room)return row;
        // The name alone needs no space after it.
        if(named&&head===lead&&!parts.some(x=>x.length)&&size(row)-1<=room)return row.slice(0,-1);
      }
      if(shortModel&&keep.length&&size(lead)<room)return [...lead,...cut(keep,room-size(lead))];
      return cut(leads.at(-1),room);
    }
    // 12-30: the harness stays beside the model wherever both fit: short of cells the effort goes first, then the gauge, and the gauge goes
    // from every row of that route at once. (`gaugeRoom`: false for a row that holds both only without it.)
    let gauges=true;
    const gaugeRoom=(lead,p,room)=>{
      if(!Array.isArray(p.gauge5)||!p.harness||!p.model_text)return true;
      const named=size(lead)+size([p.harness])+1+size([p.model_text])+1;
      return named+size(p.gauge5)-size([p.ctx])+percentWidth<=room||named+size([p.ctx])>room;
    };
    // Keep the right edge of the reading fixed before fitting the identity.
    function alignedWhoRow(lead,p,role,elapsed){
      const C=[p.ctx],gauge=p.gauge5;
      const gaugeWidth=gauges&&width>=50&&Array.isArray(gauge)?size(gauge)-size(C):0;
      const reading=gaugeWidth>0?[...clip(gauge,gaugeWidth).parts,pad(percentWidth-size(C)),...C]:C;
      // 11-30 (review of #2028): a unit route's row gives up its values in the order its one-row form (`foldRow`) does, whatever the height:
      // the effort, then the harness (the gauge before each of them, so a width where the gauge appears never costs a word the width before
      // it showed), then the percent, then the time, then the model; the name is the last to stay, with the percent alone beside it
      // where that fits before the name stands by itself.
      if(unitLabel&&lead.bare){
        const value=x=>x?[x]:[],H=value(p.harness),M=value(p.model_text),F=value(p.effort),keep=M.length?M:H;
        const forms=[[H,M,F],[H,M],[[],keep,[]]].filter(parts=>parts.some(x=>x.length));
        const readings=[reading,...(reading!==C?[C]:[])];
        const fit=head=>{
          for(const [i,parts] of forms.entries()){
            const form=[...head,...spaced(parts)],rights=readings.map(r=>elapsed?[text(elapsed,'dim'),text(' '),...r]:r);
            // (the last form, the model alone, gives its percent up before its time, and its time before the model)
            if(i===forms.length-1)rights.push(...(elapsed?[[text(elapsed,'dim')]]:[]),[]);
            for(const right of rights)
              if(size(form)+(right.length?1+size(right):0)<=inner)return right.length?[...form,pad(inner-size(form)-size(right)),...right]:form;
          }
          return null;
        };
        const named=fit(lead);
        if(named)return named;
        const name=lead.slice(0,-1);
        if(size(name)+1+size(C)<=inner)return [...name,pad(inner-size(name)-size(C)),...C];
        if(size(name)<=inner)return name;
        // 11-30 (second review): a name that has no room goes whole, and the row reads as a nameless one, in the same order (the model before its percent).
        const nameless=fit(lead.bare);
        if(nameless)return nameless;
      }
      const time=elapsed&&size(lead)+measure(elapsed)+size(reading)+2<=inner;
      const right=time?[text(elapsed,'dim'),text(' '),...reading]:reading;
      const room=inner-size(right)-1;
      if(room<1)return cut(C,inner);
      const who=whoOf(lead,p,role,room,true)||cut(lead,room);
      return [...who,pad(inner-size(who)-size(right)),...right];
    }
    // The session's NOW at `gap` cells in, on one row (ending in `…` where the value goes on; a word wider than a row goes on by
    // cells, so no row is wider than the box), none when the session has none (no empty row). Bright while the session works or
    // waits, as Fleet's NOW cell (11-30: the person asked for it dimmer, then answered "NOW  어두운것만 빼고 반영": its color is as it was).
    const nowRows=(p,kind,gap,elapsed='')=>{
      const value=clean(p?.now||'').replace(/\s+/g,' ').trim();
      if(!value)return [];
      const key=kind==='working'||kind==='blocked'?'loc_repo':'dim',room=Math.max(1,inner-gap),body=[text(value,key)];
      const stampWidth=measure(elapsed),showTime=stampWidth>0&&room>stampWidth+1;
      const lastRoom=showTime?room-stampWidth-1:room;
      const rows=wrapAll(body,room);
      // A worker's time ends the row: the value is cut with `…` before it where both do not fit.
      let row=rows[0];
      if(rows.length>1||size(row)>lastRoom)row=ellipsis(row,lastRoom);
      if(showTime)row.push(pad(room-size(row)-stampWidth),text(elapsed,'dim'));
      return [[text(' '.repeat(gap)),...row]];
    };
    const nowRow=(p,kind,gap)=>nowRows(p,kind,gap)[0]||null;
    // A doer's row without a CTX value: its time, where it has one, ends the first row (`workerBlock`).
    const sessionOf=({who,one,p,kind,gap,called=[]})=>({who,one,called,now:nowRows(p,kind,gap)});
    const sessionRowsOf=u=>[...(keepNow?[u.who||u.one]:[u.one||u.who]),...(keepNow?u.now:[]),...(keepCalled&&u.called?u.called:[])];
    function alignedSessionOf({lead,p,role,one,kind,gap,called,elapsed='',closed=false}){
      const now=nowRows(p,kind,gap,elapsed);
      const time=now.length?'':elapsed,who=alignedWhoRow(lead,p,role,time);
      // Reserve the two cells of the workers' right border on the owner's row too.
      const closedWho=closed?narrower(2,()=>alignedWhoRow(lead,p,role,time)):null;
      return {who,one,closedWho,now,called,aligned:true};
    }
    function doerRowsOf(session,closed=false){
      if(!session.aligned)return sessionRowsOf(session);
      const who=keepNow?(closed&&session.closedWho||session.who):session.one;
      return sessionRowsOf({...session,who,one:who});
    }
    // The one-row form (an owner's, and since spec rule 48 (c) its workers' too, two cells in):
    // who, then the percent and the time at the right in columns shared by every route and worker.
    function foldRow(lead0,p,role0,E){
      const value=x=>x?[x]:[];
      const M=value(p.model_text),H=value(p.harness),K=M.length?M:H,F=value(p.effort),C=value(p.ctx);
      let lead=lead0,role=role0;
      const build=(h,m,f,withContext,e,alone)=>{
        const c=withContext&&ctxWidth>0;
        const left=spaced([h,m,f]);
        const right=[...(c?[pad(ctxWidth-size(C)),...C]:[]),...(e&&timeWidth?[...(c?[text(' ')]:[]),pad(timeWidth-size(E)),...E]:[])];
        const body=[...(alone?lead.slice(0,-1):lead),...left];   // (a name alone needs no space after it)
        if(!roled(role)&&!left.length&&!(c&&size(C))&&!(e&&E.length))return {row:body,empty:true};
        return {row:right.length?[...body,pad(inner-size(body)-size(right)),...right]:body,width:size(body)+(right.length?1+size(right):0)};
      };
      const drops=routeLine==='model'?[[H,M,F,1,1],[H,M,[],1,1],[[],K,[],1,1],[[],K,[],1,0],[[],K,[],0,0]]:
        [[H,M,F,1,1],[H,M,[],1,1],[[],K,[],1,1],[[],K,[],0,1],[[],K,[],0,0]];
      // A unit's name (in the role word's place) goes whole, never cut, where no form of the row has room for it.
      // The name stays after the model has gone (the unit's name alone), as in `whoOf`.
      for(const [head,word] of unitLabel&&lead0.bare?[[lead0,role0],[lead0.bare,'']]:[[lead0,role0]]){
        lead=head;role=word;
        for(const pick of head===lead0&&unitLabel&&lead0.bare?[...drops,[[],[],[],1,0,1],[[],[],[],0,0,1]]:drops){
          if(!E.length&&pick[4]&&!pick[3])continue;   // (no time of its own: a row that gave its percent up for a time column would show neither)
          const got=build(...pick);
          if(got.empty)return null;
          if(got.width>inner)continue;
          return got.row;
        }
      }
      return null;
    }
    // Workers keep the same indentation with their box or their hanging arrow.
    // (a frame's legs stand where an owner stands, with no arrow: nobody is above them)
    function workerBlock(w,base,boxed=false,top=false){
      const p=w.paint||{},role=workerRole(w),glyph=routeGlyph({paint:p,kind:w.kind},p.harness),E=w.elapsed?[text(w.elapsed)]:[];
      const gap=boxed?2:top?base+2:base+4;
      const bare=boxed?[glyph,text(' ')]:[text(' '.repeat(base)),...(top?[]:[text('↳ ','dim')]),glyph,text(' ')];
      const lead=withBare([...bare,...roleCell(role)],bare);
      const one=foldRow(lead,p,role,E)||cut(lead,inner),called=calledRows(w.called,gap);
      if(p.ctx)
        return alignedSessionOf({lead,p,role,one,kind:w.kind,gap,elapsed:clean(w.elapsed||''),called});
      // A model name longer than the line itself is cut with `…` rather than left out.
      let who=whoOf(lead,p,role)||cut(lead,inner);
      if(!unitLabel&&size(who)<=size(lead)&&(p.model_text||p.harness))who=cut([...lead,p.model_text||p.harness],inner);
      // No CTX value, so no CTX row to carry its time: the time ends its first row, at the right edge (the effort, then the harness, give
      // way to it; where even the model does not leave it room the row keeps its values and has no time).
      const stamp=!p.ctx&&w.elapsed?clean(w.elapsed):'';
      if(stamp){
        const room=inner-1-measure(stamp),tight=whoOf(lead,p,role,room);
        if(tight&&size(tight)<=room&&size(tight)>size(lead))who=[...tight,pad(inner-size(tight)-measure(stamp)),text(stamp,'dim')];
      }
      return sessionOf({who,one,p,kind:w.kind,gap,called});
    }
    function ownerSession(r,supervising,closed){
      const lead=ownerLead(r,supervising),p=leadPaint(r),role=leadRole(r),gap=4;
      const one=foldRow(lead,p,role,[]),who=whoOf(lead,p,role),called=calledRows(r.called,gap);
      if(p.ctx)
        return alignedSessionOf({lead,p,role,one:one||who,kind:r.kind,gap,called,closed});
      return sessionOf({who,one,p,kind:r.kind,gap,called});
    }
    // Spec rule 24 (11-12), 36 (b), 11-17: the stage line under the owner: `staged 3/6: execute`, the current stage's name
    // the one thing that blinks (a failed one keeps `✕`, a done one `✓`); with no stage running, the next stage and what it
    // waits for. A route with no stage list (one-shot, direct, frame) has none: its first line says what it is. Short of
    // cells the values go from the back, whole: `owner <model>`, then the word `staged` (`3/6: execute`).
    // 11-18 (review C2): the stage a worker runs is its own (`w.stage`, a stage's name); the route's current stage is the one for a
    // worker that names none the route knows. Parallel stages each have their workers' box, in the stages' order.
    const stagesOf=r=>Array.isArray(r.stages)?r.stages:[];
    const currentAt=r=>{const stages=stagesOf(r),current=stages.findIndex(stage=>stage.current||stage.mark==='✕'),next=stages.findIndex(stage=>stage.mark!=='✓');
      return current>=0?current:next>=0?next:stages.length-1;};
    const stageGroups=(r,list)=>{
      const stages=stagesOf(r),groups=new Map();
      list.forEach((w,i)=>{const named=stages.findIndex(stage=>stage&&w.stage&&stage.name===w.stage),at=named>=0?named:currentAt(r);
        if(!groups.has(at))groups.set(at,[]);groups.get(at).push(i);});
      return [...groups.entries()].sort((a,b)=>a[0]-b[0]).map(([at,items])=>({at,items}));
    };
    function piecesOf(r){
      const current=stagesOf(r).findIndex(stage=>stage.current||stage.mark==='✕'),pieces=[];
      if(current>=0){if(r.doer_worker&&r.owner_model&&!treeOf(r))pieces.push([text('owner '+r.owner_model,'dim')]);}
      else if(r.visibility?.next)pieces.push([text(r.visibility.next,'dim')]);
      return pieces;
    }
    function placeRow(r,workers=0,limit=inner-4,given=null){
      const shape=String(r.shape||''),stages=stagesOf(r);
      if(!stageLined(r))return null;
      const at=given!==null&&stages[given]?given:currentAt(r),position=(at+1)+'/'+stages.length;
      const stage=stageCell(stages[at],stageInk(stages[at].key)),pieces=piecesOf(r);
      // Spec rule 43 (g): the workers gone for rows, the stage line ends with their count (it stays while the values before it go).
      for(const end of workers?[[text(' · ','dim'),text('worker '+workers,'dim')],[]]:[[]])for(const word of [...new Set([(stageLead(r)?stageLead(r)+' ':'')+position,position])])for(let n=pieces.length;n>=0;n--){
        const row=[text(word,'dim'),text(': ','dim'),...stage,...pieces.slice(0,n).flatMap(piece=>[text(' · ','dim'),...piece]),...end];
        if(size(row)<=limit)return row;
      }
      return cut([text(position,'dim'),text(': ','dim'),...stage],limit);
    }
    // The first line: a state mark, then the chain of kinds the route continues (`frame ✓ → code(standard)`: what is behind
    // dim with `✓`, this one bold, what is left dim; a frame route reads `frame → ??` until its direction is chosen).
    function chainParts(r,{past=true,inten=true,tail=true}={}){
      const kind=clean(r.kind_word||'').trim(),word=inten?bracketWord(r,tail):'';
      const own=name=>{const field=kindField(r,name);return [kindText(name,field),...(word?[bracket(word,field,intensityOf(r))]:[])];};
      const legs=(Array.isArray(r.chain)?r.chain:[]).filter(l=>l&&l.name);
      if(!legs.length)return kind?own(kind):[];
      const out=[];
      legs.forEach((l,i)=>{
        if(i<legs.length-1&&!past)return;
        if(out.length)out.push(text(' → ','dim'));
        out.push(...(i<legs.length-1?[text(clean(l.name)+(l.state==='done'?' ✓':''),'dim')]:own(clean(l.name))));
      });
      if(framed(r))out.push(text(' → ??','dim'));
      return out;
    }
    // A frame route whose legs are not running waits for the person's direction (its mark `◑`, not blinking).
    const directionWait=r=>framed(r)&&!live(r)&&['idle','blocked'].includes(r.kind);
    // 11-18 (the person, on the first line: "route 첫 줄 오른쪽 끝에 둔다"): the route's elapsed time stands at the right end of this
    // line, whatever the width, and the kind word with it. Short of cells the middle text (`· waiting for direction`) goes first
    // (cut with `…`, then whole), then the earlier legs of the chain, then the intensity. A route with no time leaves the end empty.
    // 11-18 (review C3; the person's picture `● code(standard) · staged 3/6          1h52m`): a route with a stage line carries its stage
    // there, whether its workers stand in a box or none run. Where no box holds the stage text the first line takes the stage's name
    // too (`· staged 3/6: execute`; `name` below). Short of cells this middle text goes first (what the stage waits for, then the name,
    // then the whole), as the waiting-for-direction text does.
    function stageForms(r,name){
      if(!stageLined(r))return [];
      const stages=stagesOf(r),at=currentAt(r),word=(stageLead(r)?stageLead(r)+' ':'')+(at+1)+'/'+stages.length;
      const forms=[];
      if(name){const stage=stageCell(stages[at],stageInk(stages[at].key)),pieces=piecesOf(r);
        for(let n=pieces.length;n>=0;n--)forms.push({named:true,parts:[text(word,'dim'),text(': ','dim'),...stage,...pieces.slice(0,n).flatMap(piece=>[text(' · ','dim'),...piece])]});}
      forms.push({named:false,parts:[text(word,'dim')]});
      return forms.map(form=>({named:form.named,parts:[text(' · ','dim'),...form.parts]}));
    }
    function headRow(r){
      const chains=[{},{tail:false},{past:false,tail:false},{past:false,inten:false}].map(o=>chainParts(r,o));
      if(!chains[0].length)return null;
      const wait=directionWait(r)?[text(' · ','dim'),text(t('direction_wait','waiting for direction'),'dim')]:[];
      const width=inner,room=width-2;     // the box's inner width, read now (the row is drawn after the box's width is given back)
      const time=clean(r.elapsed||'').trim(),retry=r.retry_at?[text(' 재개 '+clean(r.retry_at),'dim')]:[];
      // 12-18: a finished result's first line ends in its ✕ button (after the time, whose cells
      // are set aside here), so the kind chain gives way for it as it does for the time.
      const btn=resultButton(r),btnW=btn.length?size(btn)+1:0,end=(time?measure(time)+1:0)+size(retry)+btnW;
      // `blink`: the first line's dot pulses; `stage.blinks`: the stage's name blinks where it stands on this line, and the dot then stands still.
      return (blink,stage=null)=>{
        const finish=(body,named=false)=>{
          const dot=blink&&!(named&&stage&&stage.blinks);
          const mark=wait.length?{...text('◑','g_blocked'),role:'state:blocked'}:live(r)?zonePaint(r,dot?pulse('●'):{...text('●','g_work'),role:'state:working'}):routeGlyph(r);
          const row=[mark,text(' '),...body],tail=btn.length?[text(' '),...btn]:[],
            out=time?[...row,pad(Math.max(1,width-size(row)-measure(time)-size(retry)-btnW)),text(time,'dim'),...retry,...tail]:[...row,...retry,...tail];
          out.named=named;       // (whether the stage's name stands on this line: the caller draws the stage line apart when it does not)
          return out;
        };
        for(const chain of chains){
          const left=room-end-size(chain);
          if(left<0)continue;
          if(wait.length&&size(wait)<=left)return finish([...chain,...wait]);
          if(wait.length&&left>=5)return finish([...chain,...cut(wait,left)]);
          const form=stage?stageForms(r,stage.name).find(f=>size(f.parts)<=left):null;
          if(form)return finish([...chain,...form.parts],form.named);
          return finish(chain);
        }
        return finish(cut(chains.at(-1),Math.max(1,room-end)));
      };
    }
    // 11-18 (the person: "worker 부를떄 stage ~ 부분을 블록의 상단에 그려서 그냥 worker는 박스에 넣어도 되겠는데?" / "박스 여부는 내가 골라가면서 볼 수
    // 있게 그냥 옵션에 좀 넣어줘"): the setting `worker box` (`closed`, the default; `open`; `none`). A route that has workers and a stage
    // line puts its workers of that stage in one box under its owner, the stage text (`staged 3/6: execute`) on the box's top line, and
    // the stage row apart is not drawn. `closed` has all four borders, `open` only the top line and the left side, `none` the stage row
    // and the `↳` indent as before. The lines are dim; the right side of a closed box stands in one column whatever the widths of the
    // text (the row is padded in cells). Where the box's text would be under BOX_TEXT_MIN cells wide the closed box gives way to the open
    // one, and short of rows (below) the closed box's bottom line goes first. A route with no workers draws no box (its stage text stays
    // on its stage row); a frame route's legs hang under it as before.
    const BOX_TEXT_MIN=24;
    const boxSetting=OPTIONS.worker_box.includes(cfg.worker_box)?cfg.worker_box:'closed';
    const narrower=(by,fn)=>{inner-=by;try{return fn();}finally{inner+=by;}};
    function boxedWorkers(r,count){
      if(!side||!count||boxSetting==='none'||!treeOf(r))return null;
      const line=value=>({...text(value,'dim'),role:'messages'}),W=inner,list=workersOf(r),groups=stageGroups(r,list);
      const make=closed=>{
        // One box for each stage that has workers, its top line that stage's own position and name (`staged 2/4: eval-asr`).
        const by=closed?6:4,boxes=groups.map(g=>({blocks:narrower(by,()=>g.items.map(i=>workerBlock(list[i],0,true))),title:placeRow(r,0,Math.max(1,W-6),g.at)}));
        if(!boxes.length||boxes.some(box=>!box.title))return null;
        return {lines:()=>boxes.flatMap(({blocks,title})=>{
          const rows=[[text('  '),line('┌ '),...title,text(' '),line('─'.repeat(Math.max(0,W-4-size(title)-1-(closed?1:0)))+(closed?'┐':''))]];
          for(const parts of blocks.flatMap(b=>doerRowsOf(b).filter(Boolean))){
            const fit=clip(parts,W-by);
            rows.push(closed?[text('  '),line('│ '),...fit.parts,pad(W-by-fit.used),line(' │')]:[text('  '),line('│ '),...fit.parts]);
          }
          if(closed)rows.push([text('  '),line('└'+'─'.repeat(Math.max(0,W-4))+'┘')]);
          return rows;
        })};
      };
      const wide=boxSetting==='closed'&&W-6>=BOX_TEXT_MIN?make(true):null,open=make(false);
      return open?{closed:wide,open}:null;
    }
    const routeRows=[];
    within(()=>{
      for(const r of listed){
        const key='popup:ROUTE:'+r.id,title=titleOf(r),glyph=[routeGlyph(r),text(' ')],first=side?headRow(r):null;
        // 12-07: a route with no words (a direct record opened without a task) has no row of `·` under its kind line.
        const bare=!!first&&!titleOf(r,'').length;
        // Spec rule 36 (c): the title takes at most two rows, the second ending in `…`.
        // 11-30 (review of #2028): a route that records no kind has no first line of the kind's to end with its time, so the time ends
        // its title's first row, and the cells it takes are set aside before the title is fitted (no row of its own for it).
        const stamp=side&&r.elapsed&&!headRow(r)?clean(r.elapsed).trim():'',aside=stamp?measure(stamp)+1:0,boxInner=inner;
        // (the row's end is read now, inside the box: the row is drawn after the box's width is given back)
        const stampTail=row=>stamp?[pad(Math.max(1,boxInner-size(glyph)-size(row)-measure(stamp))),text(stamp,'dim')]:[];
        let names=side?wrapAll(title,inner-2-aside):[];
        // (11-30, second review: only the first row gives up the time's cells; what the title goes on with is fitted again at the whole row)
        if(aside&&names.length>1){
          let skip=[...names[0].map(x=>x.text).join('')].length;
          const rest=title.flatMap(x=>{const c=[...clean(x.text)],k=Math.min(skip,c.length);skip-=k;const t=c.slice(k).join('');return t?[{...x,text:t}]:[];});
          if(rest.length)rest[0]={...rest[0],text:rest[0].text.trimStart()};
          names=[names[0],...wrapAll(rest,inner-2)];
        }
        if(names.length>2)names=[names[0],ellipsis(names[1],inner-2)];
        setRoles(r);
        const tree=treeOf(r),open=framed(r)&&tree,base=open?2:4,workerList=tree?workersOf(r):[],boxedHere=!open&&side&&boxSetting!=='none'&&!!placeRow(r)&&workerList.length>0;
        gauges=!side||[...(open?[]:[[ownerLead(r,workerList.length>0),leadPaint(r),inner-(boxedHere&&boxSetting==='closed'?2:0)]]),
          ...workerList.map(w=>[[text(' '.repeat(boxedHere?2:open?base+2:base+4)),...roleCell(workerRole(w))],w.paint||{},boxedHere?inner-(boxSetting==='closed'?6:4):inner])]
          .every(([lead,p,room])=>gaugeRoom(lead,p,room));
        const workers=workerList.map(w=>workerBlock(w,base,false,open));
        // The `none` form: each stage's own stage row, its workers under it.
        const groups=side&&!open&&placeRow(r)?stageGroups(r,workerList).map(g=>({items:g.items,place:placeRow(r,0,inner-4,g.at)})):[];
        const supervising=workers.length>0;
        const place=side?placeRow(r):null,stages=Array.isArray(r.stages)?r.stages:[];
        const boxed=!open&&place?boxedWorkers(r,workers.length):null;
        const running=stages.find(stage=>stage.current||stage.mark==='✕');
        const session=side&&!open?ownerSession(r,supervising,!!boxed?.closed):null;
        routeRows.push({goal:goalIn(r),zone:r.zone==='direct'?'direct':'dispatch',parts:folded(r),two:side,bnow:side?null:nowRow(leadPaint(r),r.kind,2),first,
          session,
          // 12-18: a finished result's id (its ✕ button stands on its first line) and the button.
          result:resultButton(r).length?r.id:null,rbtn:resultButton(r),
          stampTail,
          names:bare?[]:names,name:bare?[]:[cut(title,inner-2-aside)],glyph,place,action:key,kind:r.kind,
          // The stage name blinks while the stage line stands and a stage runs; else the first line's dot does.
          stageBlinks:!!place&&live(r)&&running&&running.mark==='●',
          calledRows:side?null:(calledBottom.get(r)||[]).map(c=>folded(c)),calledCount:flatCalled(r).length,
          ...(tree?{tree,workers,groups,boxed,counted:workers.length?placeRow(r,workers.length):null}:{})});
      }
      for(const q of requestShown){
        // A request row opens the MESSAGES popup, where the requests read whole (as their MESSAGES rows did).
        // 11-16: beside the native area its rows read as a route's (`requestForms`, the one drawing of them).
        // (12-22: it stands chosen and open there: `request:<id>`; a discussion's own row, where no box draws it, opens on its discussion.)
        const own=withoutDiscussions([q],discussionsOf(unfiltered)).length?'request:'+q.id:'discussion:'+q.discussion;
        const key=q.topic===true?'popup:DISCUSSION':'popup:MESSAGES:'+own,f=requestForms(q,{text,measure,width:inner,arrow:'zone_request'});
        routeRows.push({goal:0,zone:'request',parts:f.one,two:side,head:f.head,titled:f.titled,
          action:key,kind:q.kind||'request-out',request:true});
      }
    });
    // 11-17 (route zones): the rows stand in their zones' order, `direct`, `dispatch`, `request`, each zone's own order kept.
    const ZONES=['direct','dispatch','request'],zoneIndex=x=>ZONES.indexOf(x.zone);
    routeRows.sort((a,b)=>a.goal-b.goal||zoneIndex(a)-zoneIndex(b));
    // No rows yet: the producer's own label stands alone; a known empty list draws no box.
    // Spec rule 45 (a): beside the native area the count leads its upper-case word (`2 ROUTE`),
    // the producer's label too (`route 3 ⠏2` → `3 ROUTE ⠏2`); the bottom layout keeps `route N`.
    const upper=value=>side?value.replace(/^route (\d+)/,'$1 ROUTE').replace(/^route\b/,'ROUTE'):value;
    const label=upper(clean(model.route_label||'').trim());
    // An open route count pulses on the shared beat while one of them runs (Fleet's g_work/g_work_off).
    const running=shown.some(live);
    // 11-17 (route zones): the box's title is the route count alone (the requests are a zone of the box, not a tab);
    // a box with requests and no route reads `ROUTE`. (12-01: the requests tab's box is the requests alone, `17 REQUESTS`, as QUESTIONS' title.)
    const routeHead=view.requestsBox?(requestList.length?[text(String(requestList.length),'loc_repo'),text(' '),{...text('REQUESTS','dim'),role:'title'}]:[]):shown.length?[running?pulse(upper('route '+total)):text(upper('route '+total),'g_idle')]:label?[text(label,'g_idle')]:requestList.length?[text(upper('route'),'g_idle')]:[];
    const routeTitle=routeHead.length?routeHead:null,routeTitleAlt=[];
    const routeChecking=!routeRows.length&&label?[{parts:[text(t('checking','Checking'))],action:'popup:ROUTE'}]:[];
    // The route box's own steps short of rows (below): its title's second rows (`keepMulti`), the
    // workers' box's end, the NOW rows, the workers, the kind rows go, every route takes one row,
    // then the box shows fewer routes and scrolls in place.
    let routeLimit=routeRows.length,keepPlace=true;
    // Short of rows: open the workers' box, then drop the NOW row.
    let keepBoxEnd=true,keepNow=true;
    // Spec rule 48 (c): the workers stay (in their box while the owners keep their context row,
    // else one row each, as their owners) or go (the kind row counts them).
    let keepWorkers=true;
    const anyWorkers=side&&routeRows.some(x=>x.tree&&x.workers.length);
    const anyCalled=routeRows.some(x=>x.calledCount>0);
    const twoFull=side&&routeRows.some(x=>x.two);
    let twoRows=twoFull;
    // Spec rule 38: who / context and time / what (two rows, then one) / which kind.
    const routeForm=x=>{
      // Under the native area (11-18) the route's NOW stands on the row under its one row (the first to go short of rows).
      if(!(twoRows&&x.two))return [x.parts,...(keepNow&&x.bnow?[x.bnow]:[]),...(keepCalled&&x.calledRows?x.calledRows:[])];
      // A request: who and age / title / status; the kind rows gone, the title and the status share a row.
      // (11-30, the person: "일부답, 최종답은 정보량도 별로 없는데 1줄이나 먹네": the status stands on the title's row, never on a row of its own.)
      if(x.request)return [x.head,x.titled];
      return routeRowsOf(x);
    };
    // 11-17 (route row 5): the kind and its intensity / the title / the owner (its `CTX` beside its model) / its NOW / the
    // stage line / the workers under it by `↳`, each with its own NOW under it. Short of rows (rule 48 (c)) the NOW rows go
    // and the owner's and the workers' first rows take the one-row form, the stage line goes (counting the workers), then
    // the workers go, then the route takes one row.
    function routeRowsOf(x){
      const workers=x.tree&&keepWorkers?x.workers:[],names=keepMulti?x.names:x.name,out=[],indent=text('  ');
      const place=!keepWorkers&&x.counted?x.counted:x.place,showPlace=keepPlace&&place;
      // 11-18: the stage text stands on the top of the workers' box, so the stage row is not drawn apart.
      const boxed=keepWorkers&&keepPlace&&x.boxed&&x.workers.length?(keepBoxEnd&&x.boxed.closed?x.boxed.closed:x.boxed.open):null;
      // 11-18 (review C3): the stage text stands on the first line unless a stage row stands apart (the `none` form, or the workers'
      // count form); beside a box it is the position alone (the box's top line has the name), with no workers the name too.
      // (A route with no first line, no kind word, has no place for it: its stage row stands as it did.)
      // 11-18 (round 5): a route with no workers (so no box) whose stage name did not fit on its first line gets the stage row back under the
      // owner (`staged 3/6: execute`), the one the box's top line carries where workers stand; with the name on the first line there is none.
      const some=!!(x.tree&&x.workers.length);
      let apart=showPlace&&!boxed&&(some||!x.first);
      if(x.first){
        const headStage=x.place&&!apart?{name:!some,blinks:x.stageBlinks}:null;
        let head=x.first(!((boxed||apart)&&x.stageBlinks),headStage);
        if(headStage&&headStage.name&&showPlace&&!head.named){apart=true;head=x.first(!x.stageBlinks,headStage);}
        out.push(head);out.push(...names.map(row=>[indent,...row]));
      }
      else out.push([...x.glyph,...names[0],...x.stampTail(names[0]),...(x.rbtn&&x.rbtn.length?[text(' '),...x.rbtn]:[])],...names.slice(1).map(row=>[indent,...row]));
      const owner=x.session?doerRowsOf(x.session,!!boxed&&boxed===x.boxed.closed).filter(Boolean):[];
      out.push(...owner);
      const standing=[text(owner.length?'    ':'  ')];
      if(boxed)out.push(...boxed.lines());
      else if(apart&&some&&keepWorkers&&x.groups.length>1)for(const g of x.groups){
        out.push([...standing,...g.place]);
        for(const i of g.items)out.push(...doerRowsOf(workers[i]).filter(Boolean));
      }else{
        if(apart)out.push([...standing,...place]);
        for(const w of workers)out.push(...doerRowsOf(w).filter(Boolean));
      }
      return out;
    }
    const routeSize=x=>routeForm(x).length;
    // Rows short, the box shows a window of the routes in the order below and scrolls in place. It takes
    // the rows of its tallest window, so wheeling it moves nothing else (11-15: v4.36.4 measured the
    // first routes in their own order, and a taller window took a head row's place).
    const rank={working:0,blocked:1,idle:2,dead:3,done:4,stale:4};
    // Rank routes within their zone when scrolling. Requests already have their own order.
    // (The routes stay the same while the panel lays out, so they are ranked once.)
    let ranked=null;
    // (Under the goals a window is chosen by the state first, so a running route is never behind another goal's finished one.)
    const routeOrder=()=>routeLimit<routeRows.length?(ranked||=[...routeRows].sort((a,b)=>
      (grouped?0:zoneIndex(a)-zoneIndex(b))||(a.zone==='request'?0:(rank[a.kind]??2)-(rank[b.kind]??2)))):routeRows;
    // (A window's rows count the named rule of each zone it shows a row of: `routeRule` below.)
    // 12-01 (1,300 routes took 7.5–8.5 s, each window measuring its routes again): every route is measured once, and the
    // window's rows and its zones slide one route at a time. The same windows, so the same rows.
    // A route's rows hang on these choices alone (`routeForm` and the rows it draws): its size is measured again when one changes.
    let sized=null;
    const routeSizes=list=>{const key=[list===routeRows,twoRows,keepNow,keepCalled,keepMulti,keepWorkers,keepPlace,keepBoxEnd,inner].join();
      if(sized?.key!==key)sized={key,sizes:list.map(routeSize)};return sized.sizes;};
    const routeWindows=()=>{const list=routeOrder(),sizes=routeSizes(list),rule=routeRule(),zones=new Map();
      let sum=0,most=0;
      const move=(i,d)=>{const zone=grouped?list[i].goal+(rule?list[i].zone:''):list[i].zone;
        sum+=d*sizes[i];const c=(zones.get(zone)||0)+d;if(c)zones.set(zone,c);else zones.delete(zone);};
      for(let i=0;i<list.length;i++){
        move(i,1);if(i>=routeLimit)move(i-routeLimit,-1);
        if(i>=routeLimit-1)most=Math.max(most,sum+(rule||grouped?zones.size*(zoneBoxes()||grouped?2:1):0));
      }
      return most;};
    // 11-17 (route zones, the person: "나로 하고 direct / 그 아래는 dispatch 라고 쓰고, 다시 그 아래에 request"): a named rule
    // (`─ direct ───`) opens each zone that has rows, in the zone's own color; a zone with no row has no rule. Short of rows the
    // content rows give way first (the steps below); a zone's rule stays as long as one row of that zone shows, in a box
    // scrolled to fewer routes too. Only when even one route with its rule does not fit, and the box would go whole, the
    // rules go (the last step before the box itself: a route without its name rather than no route).
    let keepRouteRule=!view.requestsBox;
    const routeRule=()=>keepRouteRule&&routeRows.length>0;
    // 12-02 (the person: "그 direct / dispatch / request를 각각의 박스 혹은 구역으로 나누는것을 이제 고려해도 되지 않나", then "안 1 · 상자 셋" on
    // the pictures): in the work tab each zone with rows is a box of its own, its count and name on its top line (`╭─ 2 DIRECT ── ›─╮`), where
    // the rules would stand. Its two borders take the rows one box's two borders and the two rules take, and one zone alone takes one row
    // less, so no step gives way for them; where the rules go (above) the zones go back into the one box (`5 ROUTE`) as they did.
    const zoneBoxes=()=>view.tab==='work'&&routeRule();
    const goalsMore=grouped?new Set(finishedMore.map(goalIn)).size:0;
    const routeBox=()=>kept.ROUTE?(zoneBoxes()||grouped&&routeRows.length?0:2)+(routeRows.length?routeWindows():routeChecking.length)+goalsMore:0;
    // 11-27 (the person: "dispatch랑 request 구분줄에 은은하게 동일 컬러로 해주라. 서로 구분이 약간 잘 안되고 있어서"): the rule's
    // line (the `─` before the name and the run after it; the blanks keep their dim) is the zone's hue one rung down (`zoned_<zone>`, dim), the name the lit
    // hue it was, so two zones' rules no longer read as one gray line; where no hue is shown (mono, NO_COLOR, under 256 colors)
    // the line is the dim line it was. Only the color changes: the same words, cells and rows.
    const zoneHue=model.no_color!==true&&cfg.theme!=='mono'&&(model.colors??256)>=256;
    const zoneLine=(value,zone)=>zoneHue&&styles['zoned_'+zone]?{...text(value,'zoned_'+zone),role:'zone-rule'}:{...text(value,'dim'),role:'messages'};
    // 11-30: the request zone's rule ends in the count of the requests folded away (`─ request ───── +9 ─`), where a press opens MESSAGES.
    const zoneRow=(zone,key,more=0)=>{
      const room=Math.max(0,inner-box),head=[zoneLine('─',zone),{...text(' ','dim'),role:'messages'},{...text(zone,'zone_'+zone),role:'zone'},text(' ')];
      const tail=more>0?[text(' '),text('+'+more,'loc_repo'),text(' '),zoneLine('─',zone)]:[];
      const end=size(head)+size(tail)+1<=room?tail:[];
      return boxRow({parts:[...head,zoneLine('─'.repeat(Math.max(0,room-size(head)-size(end))),zone),...end],...(end.length?{action:view.foldAction}:{})},key);
    };
    // A zone box's head counts its zone's routes as the one box's head counts them all (a recent result kept after them is not counted), in
    // that head's state color, pulsing on the shared beat while a route of the zone runs.
    const inZone=(r,zone)=>(r&&r.zone==='direct'?'direct':'dispatch')===zone;
    const zoneTitle=(zone,at=null)=>{const own=r=>(at===null||goalIn(r)===at)&&(!zone||inZone(r,zone)),n=String(countedRoutes.filter(own).length);
      return [...(+n?[shown.some(r=>live(r)&&own(r))?pulse(n):text(n,'g_idle'),text(' ')]:[]),zone?{...text(zone.toUpperCase(),'zone_'+zone),role:'zone'}:text('ROUTE','g_idle')];};
    const zoneKey=(zone,failed=failedRoute)=>failed||!(zoneHue&&styles['zoned_'+zone])?tone.route:{key:'zoned_'+zone,role:'zone-rule'};
    // The rows of one route in its box. A press on any of them opens the route popup with it unfolded; a press on a
    // finished result's ✕ button (12-18, at its first line's right end) closes that result.
    const routeItemRows=(item,boxKey)=>(item.two||item.bnow||item.calledRows&&item.calledRows.length?routeForm(item):[item.parts]).map((parts,i)=>{
      const row=boxRow({parts,action:item.action},boxKey);
      if(i===0&&item.result){
        let at=0,span=null;
        for(const p of row.parts){const w=size([p]);
          if((p.role==='button'||clean(p.text).trim()==='[✕]')&&clean(p.text).includes('✕')){span={left:at,right:at+w-1,action:'dismiss-result:'+item.result};break;}
          at+=w;}
        if(span)row.action=[span,{left:0,right:inner+1,action:item.action}];
      }
      return row;
    });
    // 12-18: the finished results past the two shown fold into one button row counting them
    // (and the failures among them); a press opens their list popup.
    const resultsMoreRow=(more,boxKey)=>{
      const failed=more.filter(r=>r.outcome_key==='g_dead').length;
      const word=t('results_more','+{n} finished').replace('{n}',String(more.length))
        +(failed?t('results_failed',' · {n} failed').replace('{n}',String(failed)):'');
      return boxRow({parts:[buttonPart(word)],action:'popup:RESULTS'},boxKey);
    };
    // 12-24: the route boxes under the goals, one goal's rows each (a box for each zone it has, one `N ROUTE` box where the zones went back
    // into one). Rows short, each goal's last lower border counts its own hidden routes.
    const routeBlocksByGoal=()=>{
      const sorted=routeOrder(),max=Math.max(0,routeRows.length-routeLimit),offset=Math.max(0,Math.min(max,Math.trunc(Number(routeScroll)||0)));
      const inView=routeRows.length?sorted.slice(offset,offset+routeLimit):routeChecking.map(x=>({...x,goal:goals.mine.length})),blocks=new Map();
      const last=Math.max(...inView.map(x=>x.goal));
      for(const at of goalPlaces){
        const items=inView.filter(x=>x.goal===at);
        if(!items.length)continue;
        const failed=!stale&&shown.some(r=>goalIn(r)===at&&r.kind==='dead'&&r.state!=='done');
        const zones=routeRule()?ZONES.filter(zone=>items.some(x=>x.zone===zone)):[''],rows=[];
        zones.forEach((zone,i)=>{
          const key=zone?zoneKey(zone,failed):failed?{key:'g_dead',role:'route-dead'}:{key:'plain',role:'route'};
          rows.push({...boxTop(zoneTitle(zone,at),key,{action:'popup:ROUTE',arrow:true}),groups:['route']});
          for(const item of items)if(!zone||item.zone===zone)rows.push(...routeItemRows(item,key));
          const end=i===zones.length-1,more=end?finishedMore.filter(r=>goalIn(r)===at):[];
          if(more.length)rows.push(resultsMoreRow(more,key));
          const hidden=end?routeRows.filter(x=>x.goal===at).length-(routeRows.length?items.length:0)+(at===last?unsent:0):0;
          rows.push(boxBottom(key,hidden?hiddenNote('↓',hidden):[],undefined,hidden?hiddenShort('↓',hidden):[]));
        });
        blocks.set(at,rows);
      }
      return {blocks,area:{offset,max,step:routeLimit}};
    };
    const routeBlockOf=()=>{
      const key=tone.route,boxes=zoneBoxes();
      // Spec rule 23: rows short, the box shows a window of the routes and scrolls
      // in place (the wheel over it). A working route comes first, then an answer
      // wait, a stopped one, a finished one; the borders count what is hidden.
      const scrolling=routeLimit<routeRows.length,sorted=routeOrder();
      const routeOffset=scrolling?Math.max(0,Math.min(routeRows.length-routeLimit,Math.trunc(Number(routeScroll)||0))):0;
      const routeStep=routeLimit,routeMax=scrolling?routeRows.length-routeLimit:0;
      const inView=sorted.slice(routeOffset,routeOffset+routeLimit);
      const above=routeOffset,below=routeRows.length-routeOffset-inView.length+unsent;
      const top=(title,k,first)=>({...boxTop(title,k,{action:view.requestsBox?'popup:MESSAGES':'popup:ROUTE',note:first&&above?hiddenNote('↑',above):[],
        short:first&&above?hiddenShort('↑',above):[],alt:routeTitleAlt,arrow:true}),groups:['route']});
      const block=boxes?[]:[top(routeTitle,key,true)];
      let before=null,requestsCounted=false,boxKey=key;
      (routeRows.length?inView:routeChecking).forEach(item=>{
        if(routeRule()&&item.zone&&(!before||before.zone!==item.zone)){
          if(boxes){
            if(before)block.push(boxBottom(boxKey));
            boxKey=zoneKey(item.zone);
            block.push(top(zoneTitle(item.zone),boxKey,!before));
          }else{
            const rule=zoneRow(item.zone,key,item.zone==='request'?requestHidden:0);
            block.push(rule);
            requestsCounted||=!!rule.action;
          }
        }
        before=item;
        block.push(...routeItemRows(item,boxKey));
      });
      if(finishedMore.length)block.push(resultsMoreRow(finishedMore,boxKey));
      // Give the folded requests a MESSAGES hit on the bottom edge when the zone rule cannot carry it.
      const count=[text('+'+requestHidden,'loc_repo')];
      const overflow=!requestsCounted&&requestHidden&&size(count)+3<=inner-2?count:[];
      const withCount=(note,gap)=>[...note,...(note.length&&overflow.length?[text(gap)]:[]),...overflow];
      const note=withCount(below?hiddenNote('↓',below):[],' · '),short=withCount(below?hiddenShort('↓',below):[],' ');
      block.push(boxBottom(boxKey,note,overflow.length?view.foldAction:undefined,size(short)+3<=inner-2?short:overflow));
      return {block,area:{offset:routeOffset,max:routeMax,step:routeStep}};
    };
    // MESSAGES (spec rules 31, 45 (b), 58; 11-16, restored from v4.36.4, the person: "메시지 형식은 퇴행했네?
    // ... 원래 형식으로 돌려. 3줄로 줄이라는게 아니라 원래는 3'건'으로 줄이자는 말이야"): a message takes two rows,
    // its head (the direction arrow in its color, the other session's number, then dim harness, time, kind
    // and a sent one's delivery state) and, two cells in, its first meaningful text in the body color on one
    // row (`…` where it goes on). MESSAGES_MAX show at most however many rows are left; `+N` on the section
    // head counts the rest. Short of rows (below) every message folds to the one-row form (arrow, number,
    // text), then fewer show from the oldest. The requests this session sent or received stand in the route
    // box (above), once; the popup reads both whole.
    const messages=painted(model.messages);
    let messageOne=false,msgTwo=side?MESSAGES_TAB:0;
    const arrowOf=m=>text(m.way,m.way==='←'?'lvl_g':'loc_repo');
    const bodyOf=m=>String(m.body||m.text||'');
    // 11-22: beside the native area an item of MESSAGES and MEM stands one cell in (a message's second row two), laid out in the cells that leaves.
    const itemIn=fn=>side?[pad(1),...narrow(fn)]:fn();
    const messageLine=m=>itemIn(()=>cut([arrowOf(m),text(' '),text(String(m.who||''),'loc_repo'),text(' '),text(bodyOf(m),'loc_repo')],inner));
    const messageTop=m=>itemIn(()=>{
      const arrow=arrowOf(m),who=text(String(m.who||''),'loc_repo');
      const delivery=Array.isArray(m.delivery)&&m.delivery[0]?[text(' · ','dim'),text(String(m.delivery[0]),m.delivery[1]||'dim')]:[];
      const pieces=[m.harness?[text(' '+m.harness,'dim')]:[],m.when?[text(' · '+m.when,'dim')]:[],m.kind?[text(' · '+m.kind,'dim')]:[]];
      // Short of cells kind, harness and time go first; the delivery state stays.
      for(const drop of [[],[2],[2,0],[2,0,1]]){
        const row=[arrow,text(' '),who,...pieces.flatMap((x,i)=>drop.includes(i)?[]:x),...delivery];
        if(size(row)<=inner)return row;
      }
      // 11-17: `awaiting delivery · why` (a sent message the other window has not taken in): the first word stays whole, its
      // why goes on as far as the row reaches and ends in `…`.
      const word=Array.isArray(m.delivery)&&typeof m.delivery[2]==='string'&&m.delivery[2]&&String(m.delivery[0]).startsWith(m.delivery[2])?m.delivery[2]:'';
      if(word){
        const lead=[arrow,text(' '),who,text(' · ','dim')],room=inner-size(lead)-measure(word);
        if(room>=0)return [...lead,text(word,m.delivery[1]||'dim'),...cut([text(String(m.delivery[0]).slice(word.length),m.delivery[1]||'dim')],room)];
        return [...cut([arrow,text(' '),who],Math.max(1,inner-3-measure(word))),text(' · ','dim'),text(word,m.delivery[1]||'dim')];
      }
      return cut([arrow,text(' '),who,...delivery],inner);
    });
    const messageBody=m=>{
      const body=wrapAll([text(bodyOf(m),'loc_repo')],inner-2),first=body[0]||[];
      return [text('  '),...(body.length>1?cut([...first,text(' '),...body[1].slice(0,1)],inner-2):first)];
    };
    // 11-26 (panel B): beside the native area a message is one row: the arrow, the other session's number, its first meaningful text, and its time
    // at the right end (dim); short of cells the text is cut. Its harness, kind and delivery state are in the MESSAGES popup.
    // 12-02 (the person: "요청에서 메시지도 마찬가지 맥락으로"): a text that goes on past its row takes a second row as a MEM record's does (`splitRow`,
    // two cells further in, `…` where it goes on); short of rows the oldest messages' second rows go first (`msgTwo`). Both rows open MESSAGES.
    const messageRowsOf=(m,two)=>narrow(()=>{
      const lead=[arrowOf(m),text(' '),text(String(m.who||''),'loc_repo'),text(' ')],when=clean(String(m.when||'')).trim(),time=when?[text(when,'dim')]:[];
      const room=inner-size(lead)-(time.length?1+size(time):0);
      if(room<4)return [cut([...lead,text(bodyOf(m),'loc_repo')],inner)];
      const [first,rest]=two&&size([text(bodyOf(m))])>room?splitRow(clean(bodyOf(m)),room,measure):[bodyOf(m),''];
      const body=cut([text(first,'loc_repo')],room);
      return [[...lead,...body,pad(inner-size([...lead,...body,...time])),...time],...(rest?[[pad(2),...cut([text(rest,'loc_repo')],inner-2)]]:[])];
    }).map(row=>[pad(1),...row]);
    const messageTotal=messages.length;
    // 12-22 (the person: "토론이 패널에서 닫혀있으면 내가 볼길이 없는데"): where the requests tab holds nothing to press and something closed in the last
    // seven days (`requests_past`), the head stands alone with that word, for a press to open the popup that lists it. (A round of a topic is
    // in the work tab's box: it is nothing to press here.)
    const pastOnly=!!view.requestsBox&&!messageTotal&&!!model.requests_past&&!(view.discussions||[]).length&&!withoutDiscussions(model.requests,[]).length;
    const messagesHead=n=>{const hidden=messageTotal-Math.min(n,messageTotal);return sectionHead([],side?'MESSAGES':'messages',hidden>0?[text('+'+hidden,'loc_repo')]:pastOnly?[text(model.labels?.requests_past||'Past','loc_repo')]:[]);};
    // The newest messages (in their order, the newest last).
    const messageRows=n=>n>0?messages.slice(-n).flatMap((m,i,shown)=>side?messageRowsOf(m,shown.length-1-i<msgTwo):messageOne?[messageLine(m)]:[messageTop(m),messageBody(m)]):[];
    // MEM (spec rule 46; 11-16, v4.36.4's two rows restored, the person: "메모리도 메시지랑 같은 맥락이야"): the
    // newest saved memory records of this repository and the global ones together, newest first,
    // MEM_MAX at most, each a dim head row and, two cells in, its headline in the body color on up to
    // two rows (the second ending in `…` where it goes on). The head keeps what the person asked for on
    // 11-15 ("전역인지 여기 레포인지, 영구적인지, 일시적인이"): `◆` durable or `◇` working (`·` for a record that
    // names no tier), its scope and its kind as the memory system names them, and its age
    // (`◆ project · decision · 10m`); short of cells the kind leaves, then the scope (the mark and the
    // age stay). Short of rows (below) every headline takes one row, then fewer records show. No popup:
    // its head has no `›`.
    // 11-20 (the person: "메모리 내용은 한줄로 바꾸고 (지금은 두줄이네) 메시지 처럼 팝업이 가능하게"): a record is one row, as a message's one-row form
    // (`messageLine`): its mark, age and kind dim, then the headline in the body color (`…` where it goes on; the kind goes first where the
    // headline would be left under 14 cells). A press on it opens the MEM popup (below, `memoryEntries`) on that record.
    // 11-27 (the person: "그 앞의 종류가 중요한데 그거 에따라서 컬러를 부여해주고"): the kind word alone takes its group's color (`memGroupKey`); the
    // mark, the age, the cells and the order are as they were.
    // 12-01: the kind word stays on every row or goes from every row (it goes when any row would leave its headline under 14 cells), so the rows
    // with a color cue and the rows without do not mix.
    const memLead=(m,withKind)=>{
      const mark=m.tier==='durable'?'◆':m.tier==='working'?'◇':'·';
      const words=(withKind?[mark,m.age,m.kind]:[mark,m.age]).filter(Boolean),key=withKind&&m.kind?m.group:'';
      return key?[text(words.slice(0,-1).join(' ')+' ','dim'),text(m.kind,key),text(' ','dim')]:[text(words.join(' ')+' ','dim')];
    };
    // (Only the rows shown count: a record folded away by a short panel does not take the kind word from the rows that stand; 12-02: nor does
    // one whose headline goes on to its second row, `memTwo`, below.)
    const memKind=()=>memItems.slice(0,take.MEM).every((m,i)=>{const room=inner-size(memLead(m,true));return room+(i<memTwo&&room>=4?inner-2:0)>=14;});
    const memLine=m=>itemIn(()=>cut([...memLead(m,memKind()),text(m.text,'loc_repo')],inner));
    // 12-02 (the person: "메모리는 하나의 기억마다 두줄씩은 쓸 수 있게 해주고"): a headline that goes on past its row takes a second row, two cells
    // further in (under the age, the mark's column left clear): the rest, broken at a blank past the first row's first third, `…` where it goes on.
    // Short of rows the oldest records' second rows go first (`memTwo`). Both rows open the record's popup (`popup:MEM:<n>`).
    let memTwo=MEM_MAX;
    const memRows=(m,i)=>{
      const two=i<memTwo&&narrow(()=>{const lead=memLead(m,memKind()),room=inner-size(lead);if(room<4||measure(m.text)<=room)return null;
        const [first,rest]=splitRow(m.text,room,measure);return [[...lead,text(first,'loc_repo')],[pad(2),...cut([text(rest,'loc_repo')],inner-2)]];});
      return (two?two.map(row=>[pad(1),...row]):[memLine(m)]).map(row=>Object.assign(row,{action:'popup:MEM:'+i}));
    };
    // 12-01 (panel tabs): the records tab's STATUS and BACKLOG, as the head listed them (STATUS its head alone, BACKLOG its head and the
    // items the backend ranked, five at most since 12-02), each a section under QUESTIONS (then MEM); a press opens its popup.
    const recordDocs=view.records||{},recordStatus=docOf(recordDocs.status),recordBacklog=docOf(recordDocs.backlog),recordBoard=docOf(recordDocs.board);
    const sentItems=doc=>(doc&&Array.isArray(doc.items)?doc.items:[]).filter(i=>i&&typeof i==='object'&&clean(i.text).trim()).slice(0,BACKLOG_MAX);
    const recordItems=sentItems(recordBacklog),boardItems=sentItems(recordBoard);
    // 12-09 (sian 1209 §3.7): a BOARD item as a BACKLOG topic's row, `  · Deadline on the 12th`, cut with `…`, and ` ›` at the right end of
    // one that ends in a link.
    const boardLine=item=>cut([pad(2),text('· ','dim'),text(clean(item.text).trim(),'loc_repo')],inner);
    // The heads of the two parts (B): ` STATUS 5        ›` (the board's whole count; the word dim, not titled, where its document is not there) and
    // ` BACKLOG +40 ›` for a backlog with 40 named topics, at every number of preview rows.
    // (12-01: in the records tab a head stands as a section's, at the row's start: `inset` false.) 12-02 (the person: "백로그에 주제 개수 + 세부
    // task 개수를 다 표시하자"): there `BACKLOG 39 · 128 ›`, the topics and every job (`counts.items`; a partial read `+` on each); short of cells,
    // or from a backend that sends no job count, the head as before.
    const listHeadOf=(entry,inset=true)=>{
      const doc=entry.doc,faint=doc.has_doc!==true,total=entry.total,within=fn=>inset?[pad(IND),...narrow(fn)]:fn();
      // (12-08: the memo board's head as STATUS's, ` BOARD 4 ›`: its items. 12-09: ` BOARD 48 · over ›` where a line runs past its cells or a
      // part past its five, the word the caution yellow.)
      const over=entry.name==='BOARD'&&doc.over===true&&!faint?[text(' · ','dim'),text(t('board_over','over'),'lvl_y')]:[];
      // 12-18: beside the native area the STATUS and BACKLOG heads are the document buttons
      // themselves, in the one button shape (no `›` at the row's end; the press stays). The
      // BOARD head keeps its section form, and a missing document keeps its dim word.
      if(entry.name==='STATUS'){
        if(!side)return within(()=>sectionHead([],entry.name,!faint&&total>0?[text(String(total),'loc_repo'),...over]:[],[[]],true,faint));
        return within(()=>[buttonPart('STATUS'+(!faint&&total>0?' '+total:''),faint?'dim':'loc_repo'),...over]);
      }
      if(entry.name==='BOARD')return within(()=>sectionHead([],entry.name,!faint&&total>0?[text(String(total),'loc_repo'),...over]:[],[[]],true,faint));
      const badge=faint?'':topicBadge(doc);
      const word=faint?text('BACKLOG','dim'):{...text('BACKLOG','plain'),bold:true};
      const c=doc.counts||{},more=doc.more===true?'+':'',pair=!inset&&!faint&&[c.topics,c.items].every(n=>Number.isInteger(n)&&n>=0);
      const tries=[...(pair?[' '+c.topics+more+' · '+c.items+more]:[]),...(badge?[' '+badge]:[]),''];
      // (12-23: beside the pair, dim and only where it fits, the jobs installed and not seen working yet; they are not in the pair's numbers)
      const late=pair&&c.installed>0?[text(' '+c.installed+' installed','dim')]:[];
      return within(()=>{
        if(side||!inset)for(const label of tries){const btn=[buttonPart('BACKLOG'+label,faint?'dim':'loc_repo')];if(size(btn)<=inner)return size([...btn,...late])<=inner?[...btn,...late]:btn;}
        for(const label of tries){const head=[word,...(label?[text(label,'plain')]:[])],rest=inner-size(head);if(rest>=0)return head;}
        return cut([word],inner);});
    };
    // A BACKLOG item (B; the person picked "백로그는 상태 첫 열"): `  · Ready   TASK 11-26 Fit long titles`: the dim dot, the state in seven cells
    // (Discuss and Waiting the caution yellow, bold; Ready dim; none `—`), the kind in four (the colour table's: FIX yellow, TASK green, NOTE and TBD
    // dim), the date (`MM-DD` this year, `YY-MM-DD` another, `—` none; as wide as the widest the rows show, so the titles stand in one column), from
    // 55 cells inside the area in eight, then the title. The priority is not drawn.
    // Short of cells the title is cut (at 30 cells wide `Fi…`, the date kept); under three cells of it the date goes, then the kind.
    const STATE_WORDS={discuss:{word:'Discuss',key:'lvl_y',bold:true},ready:{word:'Ready',key:'dim'},waiting:{word:'Waiting',key:'lvl_y',bold:true}};
    const yearDoc=backlogDoc||recordBacklog,thisYear=yearDoc&&Number.isInteger(yearDoc.year)?yearDoc.year:new Date().getFullYear();
    const dayOf=item=>{const date=String(item.date||'');return /^\d{4}-\d{2}-\d{2}$/.test(date)?(date.startsWith(thisYear+'-')?date.slice(5):date.slice(2)):'—';};
    const backlogLine=(item,days=5)=>{
      if(item.key?.startsWith('t:'))return cut([pad(2),text('· ','dim'),text(clean(item.text).trim(),'loc_repo')],inner);
      const kind=KIND_WORDS[item.kind]||KIND_WORDS.tbd,st=STATE_WORDS[item.state];
      const state=st?{...text(st.word.padEnd(7)+' ',st.key),...(st.bold?{bold:true}:{})}:text('—'.padEnd(7)+' ','dim');
      const area=cut([text(clean(String(item.area||'')).trim()||'—','dim')],8);
      const kindCol=[text(kind.word.padEnd(4),kind.key)],dayCol=[text(' '+dayOf(item).padEnd(days)+' ','dim')],areaCol=inner>=55?[...area,pad(9-size(area))]:[];
      const title=[text(clean(item.text).trim(),'loc_repo')];
      for(const cols of [[...kindCol,...dayCol,...areaCol],[...kindCol,...dayCol],[...kindCol,text(' ')]]){
        const lead=[pad(2),text('· ','dim'),state,...cols],room=inner-size(lead);
        if(room>=3)return [...lead,...cut(title,room)];
      }
      return cut([pad(2),text('· ','dim'),state,...title],inner);
    };
    // 12-08 (the person: "그 세션이 돌리는 쉘이나 명령들이 패널에 떴으면", then "작업 탭에 SHELL 상자"): in the work tab, under the
    // route boxes, the session's own shell and background commands, one row each: its mark (`⠋` turning while it runs, `✓` exit 0,
    // `✕ 3`, `◌` unknown), its name (the description, else the command as redacted) and its time at the right; under the first one
    // running, the last line of its output, dim. A finished one stays Fleet's 15 minutes. A press anywhere opens the SHELL popup.
    // Short of rows it gives way before any other box: the output's line, then its rows (`↓ 2 more` counts the rest), then all but
    // its head row; its head goes just before the route box would.
    // 12-09 (the person: "실제 쉘파일 명령어나 종류 같은 것들도 함께 표시해서 두줄 정도가 뜨게끔 해줘."): each command takes a second row, two
    // cells in, dim: its kind (`background`, `exec_command`, `셸` …) and, where the first row is the description, the command as
    // redacted (`background python3 tools/run-tests.py`); a first row that is the command already is not repeated (its kind alone), and a
    // command with neither has no second row. Past the box its end is cut, no `…`; where the program's name would not stand whole the kind
    // goes first. The kind is this session's own (all its commands are), so it takes no harness color (PEERS and requests color another
    // session's). Short of rows the second rows go after the output's line and before the rows, the last command's first (`take.SHELL_TWO`).
    const shells=view.tab==='work'&&Array.isArray(model.shells)?model.shells.filter(j=>j&&typeof j==='object'&&clean(j.name).trim()):[];
    // 12-14 (the person: "예약같은 정보들은 패널에 어떻게 뜨게 못하나?"): the work tab's SCHEDULED box, under SHELL:
    // reservations this session left behind (systemd user timers), one row each: its
    // mark (`◷` scheduled, `✓` ran, `✕` failed, `◌` cancelled-suspected/unknown), its elapse, its name and the
    // state word at the right. Short of rows it gives way before SHELL (the ladder below); a press opens the popup.
    const scheduled=view.tab==='work'&&Array.isArray(model.scheduled)?model.scheduled.filter(j=>j&&typeof j==='object'&&clean(j.name).trim()):[];
    const shellTail=()=>take.SHELL_TAIL>0&&take.SHELL>0&&shells[0]?.state==='running'&&Array.isArray(shells[0].lines)&&clean(shells[0].lines.at(-1)||'').trim()?1:0;
    const shellSecond=j=>{
      const kind=clean(j.kind).trim(),detail=clean(j.detail).trim(),room=inner-box-2,program=detail.split(/\s+/)[0]||'';
      const lead=kind&&(!detail||measure(kind)+1+measure(program)<=room)?[text(kind,'dim')]:[];
      return [...lead,...(lead.length&&detail?[text(' ','dim')]:[]),...(detail?[text(detail,'dim')]:[])];
    };
    // (`take.SHELL_TWO`: how many of the shown commands' second rows stand, from the first; a command with none is not counted.)
    const shellTwos=()=>take.SHELL>0?Math.min(take.SHELL_TWO,shells.slice(0,Math.min(take.SHELL,shells.length)).filter(j=>shellSecond(j).length).length):0;
    const shellSize=()=>!kept.SHELL?0:take.SHELL>0?2+Math.min(take.SHELL,shells.length)+shellTail()+shellTwos():1;
    const shellLine=j=>{
      const room=inner-box,mark=j.state==='running'?{...text(spinGlyph.text,'g_work'),spin:true}:text(clean(j.mark),j.mark_key||'dim');
      const time=clean(j.time)?[text(' '),text(clean(j.time),'dim')]:[],name=cut([text(clean(j.name),'loc_repo')],Math.max(0,room-size([mark])-1-size(time)));
      return [mark,text(' '),...name,pad(room-size([mark])-1-size(name)-size(time)),...time];
    };
    const shellBlock=()=>{
      const count=String(shells.length),act='popup:SHELL',head=[shells.some(j=>j.state==='running')?pulse(count):text(count,'g_idle'),text(' '),{...text('SHELL','dim'),role:'title'}];
      if(!(take.SHELL>0))return [{parts:sectionHead([head[0]],'SHELL'),action:act}];
      const n=Math.min(take.SHELL,shells.length),hidden=shells.length-n,block=[boxTop(head,'dim',{action:act,arrow:true})];
      let twos=0;
      shells.slice(0,n).forEach((j,i)=>{block.push(boxRow({parts:shellLine(j),action:act},'dim'));
        const second=shellSecond(j);
        if(second.length&&twos++<take.SHELL_TWO)block.push(boxRow({parts:[pad(2),...second],action:act},'dim'));
        if(!i&&shellTail())block.push(boxRow({parts:cut([text('  └ ','dim'),text(clean(j.lines.at(-1)),'dim')],inner-box),action:act},'dim'));});
      block.push(boxBottom('dim',hidden?hiddenNote('↓',hidden):[],act,hidden?hiddenShort('↓',hidden):[]));
      return block;
    };
    const schedSize=()=>!kept.SCHEDULED?0:take.SCHEDULED>0?2+Math.min(take.SCHEDULED,scheduled.length):1;
    const schedLine=j=>{
      const room=inner-box,mark=text(clean(j.mark)||'◌',j.mark_key||'dim');
      const when=clean(j.when)?[text(clean(j.when),'dim'),text(' ')]:[];
      const word=clean(j.word)?[text(' '),text(clean(j.word),'dim')]:[];
      const name=cut([text(clean(j.name),'loc_repo')],Math.max(0,room-size([mark])-1-size(when)-size(word)));
      return [mark,text(' '),...when,...name,pad(room-size([mark])-1-size(when)-size(name)-size(word)),...word];
    };
    const scheduledBlock=()=>{
      const count=String(scheduled.length),act='popup:SCHEDULED',head=[text(count,'g_idle'),text(' '),{...text('SCHEDULED','dim'),role:'title'}];
      if(!(take.SCHEDULED>0))return [{parts:sectionHead([head[0]],'SCHEDULED'),action:act}];
      const n=Math.min(take.SCHEDULED,scheduled.length),hidden=scheduled.length-n,block=[boxTop(head,'dim',{action:act,arrow:true})];
      scheduled.slice(0,n).forEach(j=>{block.push(boxRow({parts:schedLine(j),action:act},'dim'));});
      block.push(boxBottom('dim',hidden?hiddenNote('↓',hidden):[],act,hidden?hiddenShort('↓',hidden):[]));
      return block;
    };
    // 12-16 (the person: "세션간 토론은 … 패널에서도 독립된 형식으로 띄워여할것 같아", "연 / 나 는 좀 이상한데? PEERS 같은 형식을 참고하자(깃발을
    // 쓰라는 소리는 아니고)", then the picked sketch): in the requests tab, above REQUESTS, one box for each discussion between sessions, in the
    // request zone's line (the work tab's request box's), its top line `╭─ 1 DISCUSSION ── 18분 ›─╮` (the count on the first box alone; the time
    // left yellow, `끝` green once it ended):
    //   `⇄ <title>`              the request zone's `⇄` (`✓` green, `✕` red once ended), the title bold;
    //   `[74]  ─ [c2] [d4]`      PEERS' drawing without its flag: the session that opened it, two cells, a dim dash, the sessions in it, each
    //                            number in its harness's color, this window's own bold (`peerNumber`); no word says who is who;
    //   `[c2]   일부✓ 확인· 최종·` each session's turns at the right end (done green, `·` not yet, dim; `✕` red), the words going before the marks;
    //   `다음: [74] 추가 확인`    whose turn is next and what, yellow, the numbers drawn as above.
    // Ended: `결론:`, `남은 이견:` (a `[c2]` in them drawn as a number) and `근거:` (dim) under the number row, the turn rows gone; it stays as a
    // request does (the backend's afterglow). Every row is the backend's word; a press opens MESSAGES, whose top reads the discussion by time.
    // Short of rows (after the requests' two-row form) the evidence, turns and numbers go, then boxes from the last (`↓ 1 more` on the last
    // shown). The next turn, then any delivery warnings, stay while the box can stand whole: they go only after the requests' rows, MESSAGES,
    // MEM, GIT and SHELL have given way, just before REQUESTS' box goes (the row that says whose turn it is never yields to a message row).
    // The last box goes after REQUESTS. Short of cells the title, then a line's text
    // is cut with `…`, the turn words go before their marks, and the numbers after the first go from the back as PEERS' do (`+1`).
    const discussions=Array.isArray(view.discussions)?view.discussions:[];
    const discKey=()=>zoneHue&&styles.zoned_request?{key:'zoned_request',role:'zone-rule'}:{key:'plain',role:'route'};
    const discEntry=e=>e&&typeof e==='object'&&clean(e.tag).trim()?e:null;
    const discMembers=d=>(Array.isArray(d.members)?d.members:[]).filter(discEntry);
    // A text whose `[c2]` names a session of the discussion: that number drawn as the number row draws it.
    const discTagged=(value,key,known)=>clean(value).split(/(\[[0-9a-z]{1,8}\])/).filter(Boolean).map(piece=>{
      const e=/^\[([0-9a-z]{1,8})\]$/.test(piece)?known.get(piece.slice(1,-1)):null;return e?peerNumber(e):text(piece,key);});
    const discNumbers=(opener,members,room)=>{
      const build=keep=>[pad(2),...(opener?[peerNumber(opener),text('  '),text('─','dim')]:[]),
        ...members.slice(0,keep).flatMap((m,i)=>[...(i||opener?[text(' ')]:[]),peerNumber(m)]),...(keep<members.length?[text(' +'+(members.length-keep),'dim')]:[])];
      for(let keep=members.length;keep>=0;keep--){const row=build(keep);if(size(row)<=room)return row;}
      return cut(build(0),room);
    };
    const discTurns=(m,words)=>(Array.isArray(m.turns)?m.turns:[]).filter(x=>x&&typeof x==='object').flatMap((x,i)=>{
      const mark=clean(x.mark).trim()||'·',key=mark==='✓'?'lvl_g':mark==='✕'?'lvl_r':'dim';
      return [...(i?[text(' ')]:[]),text((words?clean(x.word).trim():'')+mark,key)];});
    const discMember=(m,room)=>{
      const lead=[pad(2),peerNumber(m)];
      for(const words of [true,false]){const turns=discTurns(m,words),gap=room-size(lead)-size(turns);if(turns.length&&gap>=1)return [...lead,pad(gap),...turns];}
      return cut(lead,room);
    };
    let discMemo=new Map();
    // 12-16: a direction check of a framed route, in the work tab's box (the person: "토론은 그냥 프롬프트 창에서 해도 상관없지?": the box says
    // where it stands and takes no answer itself). Open: `frame · 물을 것 N` with the route's time, and `◑ 답 필요: …` while a question of this
    // route is answered here (a press opens that question's popup). Ended: `결론:` · `정한 것 N · 대신 정함` · `남은 쟁점:` · `이어진 작업:` (a
    // press opens that route). Short of rows `남은 쟁점` goes first, then `이어진 작업` (and `frame · 물을 것`), then `정한 것`.
    const directionWaitHere=d=>(summary?.waits||[]).find(w=>w.answerable&&w.route===d.id);
    const nextRoute=id=>routes.find(r=>r&&r.id===id);
    // (`unfiltered`: the routes as the backend sent them, this box's own route among them; the popup opens from those.)
    const known=id=>(Array.isArray(unfiltered.routes)?unfiltered.routes:[]).some(r=>r&&r.id===id);
    // The next work opens where the ROUTE popup can open it (Fleet knows it for this session, `open`, or its row stands here); else its
    // line is drawn without the arrow, and a press is the box's own (the review of #2530: the line never names one work and opens another).
    const nextOpens=l=>!!l&&typeof l.route==='string'&&!!l.route&&(l.open===true||known(l.route));
    const directionAction=d=>{
      if(d.kind==='talk')return 'popup:DISCUSSION';
      const wait=d.done!==true?directionWaitHere(d):null;
      if(wait)return 'question:'+wait.open;
      const upcoming=(d.lines||[]).find(l=>l&&l.field==='next');
      if(nextOpens(upcoming))return 'popup:ROUTE:'+upcoming.route;
      return known(d.id)?'popup:ROUTE:'+d.id:'popup:ROUTE';
    };
    const directionRowsOf=(d,room)=>{
      const done=d.done===true,mark=clean(d.mark).trim()||(done?'✓':'⇄'),out=[];
      out.push({kind:'title',parts:[text(mark,done?'lvl_g':'zone_request'),text(' '),...cut([{...text(clean(d.title).trim()||d.id,'loc_repo'),bold:true}],Math.max(0,room-2))]});
      // 12-22: a topic with rounds between sessions: its rows as the backend worded them, each part `[text, key]` (`discussion_record._round_rows`).
      if(d.kind==='talk'&&Array.isArray(d.rows)){
        for(const r of d.rows){
          const parts=(Array.isArray(r.parts)?r.parts:[]).map(([t,k])=>text(clean(t),k||undefined)),over=size(parts)-room;
          // (short of cells the spaces a row hangs under the words by go before its own words do: `→ 2차에 넣음 · 둘 다 받음 ✓`)
          if(over>0&&parts[1])parts[1].text=parts[1].text.replace(/^ +/,s=>s.slice(Math.min(s.length,over)));
          out.push({kind:r.kind,parts:cut(parts,room)});
        }
        return out;
      }
      // (12-22: a discussion's lines stand while it is open too: `정해진 것 N:` · `이견 N` · `열린 것 N:`, and `로드맵:` once it ended.)
      if(!done&&d.kind!=='talk'){
        const meta=d.meta&&typeof d.meta==='object'?d.meta:{},word=clean(meta.text).trim(),time=clean(meta.elapsed).trim();
        const head=[pad(2),...cut([text(word,'dim')],Math.max(0,room-2))],gap=room-size(head)-measure(time);
        out.push({kind:'member',parts:time&&gap>=1?[...head,pad(gap),text(time,'dim')]:head});
        const wait=directionWaitHere(d);
        if(wait){
          // (the question the QUESTIONS box's row of that wait shows, the one a press opens on; the backend's first question where it has none)
          const ask=d.ask&&typeof d.ask==='object'?d.ask:{},said=(Array.isArray(wait.line)?wait.line:[]).map(p=>clean(p&&p.text)).join('').trim();
          const q=said&&said!=='?'?said:clean(ask.text).trim();
          out.push({kind:'need',parts:cut([pad(2),{...text('◑','g_blocked'),role:'accent'},text(' '),{...text(clean(ask.label).trim(),'g_blocked'),role:'accent'},...(q?[text(' '+q,'loc_repo')]:[])],room)});
        }
      }else for(const l of (Array.isArray(d.lines)?d.lines:[]).filter(l=>l&&typeof l==='object')){
        const label=clean(l.label).trim(),body=clean(l.text).trim();
        if(l.field==='next'){
          // The next work as its route row draws it (kind, form and intensity in their own colors), shorter forms before it is cut.
          const route=nextRoute(l.route),opens=nextOpens(l),lead=[pad(2),text(label+' ','loc_repo')],tail=[];
          const forms=route?[chainParts(route,{past:false}),chainParts(route,{past:false,tail:false}),chainParts(route,{past:false,inten:false})].filter(f=>f.length):[];
          const shapes=forms.length?forms:[[text(body,'loc_repo')]];
          const fit=shapes.find(f=>size(lead)+size(f)+size(tail)<=room)||shapes[shapes.length-1];
          out.push({kind:'member',parts:[...cut([...lead,...fit],Math.max(0,room-size(tail))),...tail],action:opens?'popup:ROUTE:'+l.route:undefined});
        }else if(l.field==='decided'||l.field==='dissent')out.push({kind:'numbers',parts:cut([pad(2),text(label,'loc_repo'),...(body?[text(' · ','dim'),text(body,'lvl_y')]:[])],room)});
        else out.push({kind:l.field==='remaining'?'evidence':'line',parts:cut([pad(2),text(label+' ','loc_repo'),text(body,'loc_repo')],room)});
      }
      return out;
    };
    const discRowsOf=d=>{
      const room=Math.max(0,inner-box),memo=d.id+'\0'+room;
      if(discMemo.has(memo))return discMemo.get(memo);
      if(d.kind==='direction'||d.kind==='talk'){const rows=directionRowsOf(d,room);discMemo.set(memo,rows);return rows;}
      const done=d.done===true,opener=discEntry(d.opener),members=discMembers(d),out=[];
      const known=new Map([opener,...members].filter(Boolean).map(e=>[clean(e.tag).trim(),e]));
      const mark=clean(d.mark).trim()||(done?'✓':'⇄');
      out.push({kind:'title',parts:[text(mark,mark==='✓'?'lvl_g':mark==='✕'?'lvl_r':'zone_request'),text(' '),
        ...cut([{...text(clean(d.title).trim()||d.id,'loc_repo'),bold:true}],Math.max(0,room-2))]});
      if(opener||members.length)out.push({kind:'numbers',parts:discNumbers(opener,members,room)});
      if(!done){
        for(const m of members)out.push({kind:'member',parts:discMember(m,room)});
        for(const m of members){
          const delivery=clean(m.delivery?.head).trim();
          if(delivery)out.push({kind:'delivery',parts:cut([pad(2),peerNumber(m),text(' '+delivery,'lvl_y')],room)});
        }
        const next=d.next&&typeof d.next==='object'?d.next:null,who=next?(Array.isArray(next.who)?next.who:[]).filter(discEntry):[];
        if(next&&(who.length||clean(next.word).trim()))out.push({kind:'next',parts:cut([pad(2),text(clean(next.label||'').trim()+' ','lvl_y'),
          ...who.flatMap((e,i)=>[...(i?[text(' ')]:[]),peerNumber(e)]),text(' '+clean(next.word).trim(),'lvl_y')],room)});
      }else for(const l of (Array.isArray(d.lines)?d.lines:[]).filter(l=>l&&typeof l==='object'&&clean(l.text).trim())){
        const key=l.evidence===true?'dim':'loc_repo';
        out.push({kind:l.evidence===true?'evidence':'line',parts:cut([pad(2),text(clean(l.label||'').trim()+' ',key),...discTagged(clean(l.text).trim(),key,known)],room)});
      }
      discMemo.set(memo,out);
      return out;
    };
    const discShown=()=>Math.min(take.DISC_BOXES,discussions.length);
    const discOptional={evidence:'DISC_EVIDENCE',member:'DISC_MEMBERS',numbers:'DISC_NUMBERS',next:'DISC_NEXT',delivery:'DISC_DELIVERY'};
    const discBoxRows=d=>discRowsOf(d).filter(r=>!discOptional[r.kind]||take[discOptional[r.kind]]);
    const discSize=()=>!kept.DISCUSSION?0:discussions.slice(0,discShown()).reduce((n,d)=>n+2+discBoxRows(d).length,0);
    const discBlock=(at=null)=>{
      const key=discKey(),n=discShown(),hidden=discussions.length-n,block=[],own=d=>at===null||checkAt(goals,d)===at,first=discussions.findIndex(own);
      discussions.slice(0,n).forEach((d,i)=>{
        if(!own(d))return;
        // (A direction check's box opens its own question or route; a discussion between sessions opens MESSAGES on that discussion,
        // `popup:MESSAGES:discussion:<id>`, 12-16.)
        const direction=d.kind==='direction'||d.kind==='talk',boxAct=direction?directionAction(d):'popup:MESSAGES:discussion:'+d.id;
        const head=[...(i!==first?[]:[text(String(discussions.filter(own).length),'loc_repo'),text(' ')]),{...text('DISCUSSION','dim'),role:'title'}];
        const word=direction&&d.kind!=='talk'&&d.done!==true?(directionWaitHere(d)?clean(d.need).trim():''):clean(d.note).trim();
        const note=word?[text(word,d.done===true?'lvl_g':'lvl_y')]:[];
        block.push({...boxTop(head,key,{action:boxAct,note,arrow:true}),groups:['discussion']});
        for(const r of discBoxRows(d))block.push(boxRow({parts:r.parts,action:r.action||boxAct},key));
        const more=i===n-1&&hidden>0;
        block.push(boxBottom(key,more?hiddenNote('↓',hidden):[],boxAct,more?hiddenShort('↓',hidden):[]));
      });
      return block;
    };
    // 12-24 (the decided look): a goal's heading: `GOAL` (green and bold while something runs under it, dim otherwise), its end state in bold on up
    // to two rows, the number of the window that set it at the right end, under them the person's words on one dim row. The other
    // windows that worked on it stand in its popup (`goalWorked`; 12-30, the person: a row of its own is not worth it). Routes
    // under no goal have the heading `GOAL 없음`. Then, an empty row apart so they do not read as the last goal's, SHELL and SCHEDULED.
    // Last (12-29) the goals that stand still, rest or ended, a row each (`stillGoalRow`), after any of them a box still stands under.
    // A press on a heading opens that goal (`popup:GOAL:<id>`). Short of rows, before any box gives a row: those empty rows,
    // the person's words, the end state's second row, and once SHELL and SCHEDULED gave theirs the still goals' rows but
    // one that counts them (`멈춘 목표 4 ›`, a press lists them: `popup:GOAL:still`). A heading keeps its one row to the last (only where the headings alone are more than the rows does the count
    // of the last ones stand for them); one none of whose routes stands in a box, `GOAL 없음` too, says what it holds: how many run (`도는 2`), then the
    // rest as a box's lower border counts them (`↓1`). So a route is always seen or counted.
    const GOAL=5,runs=n=>t('goal_running','도는 {n}').replace('{n}',String(n));
    const checksIn=at=>discussions.filter(d=>checkAt(goals,d)===at),loose=goals.mine.length;
    const holds=at=>checksIn(at).length>0||shown.some(r=>goalIn(r)===at),lowGoals=goals.still.map((goal,i)=>({goal,at:loose+1+i}));
    const heads=!grouped?[]:[...goals.mine.map((goal,at)=>({goal,at})),...(routeChecking.length||holds(loose)?[{goal:null,at:loose}]:[]),...lowGoals.filter(x=>holds(x.at))];
    const stillRows=lowGoals.filter(x=>!holds(x.at)),stillRow=stillGoalRow(goals.still,{text,measure,clean,t,cut,width:inner});
    const runningRoutes=at=>stale?0:countedRoutes.filter(r=>goalIn(r)===at&&(r.kind==='working'||r.kind==='blocked')).length;
    const goalMark=on=>on?{...text('GOAL','lvl_g'),bold:true}:text('GOAL','dim');
    const goalNumber=goal=>goal.own&&typeof goal.own==='object'&&clean(goal.own.tag).trim()?[{...text('['+clean(goal.own.tag).trim()+']',goal.own.key||'dim'),...(goal.own.me===true?{bold:true}:{})}]:[];
    // The right end of a heading's first row: the counts (where it says some) and the number, the ones that leave the words six cells.
    const goalEnd=(goal,run,rest=0)=>{const count=[...(run?[text(runs(run),'lvl_g')]:[]),...(run&&rest?[text(' ')]:[]),...(rest?[text('↓'+rest,'dim')]:[])],number=goalNumber(goal);
      for(const parts of [[...count,...(count.length&&number.length?[text(' ')]:[]),...number],count,run+rest?[text('↓'+(run+rest),run?'lvl_g':'dim')]:[]])
        if(parts.length&&inner-GOAL-size(parts)-1>=6)return parts;return [];};
    const goalLine=(mark,words,end)=>[mark,text(' '),...words,...(end.length?[pad(inner-GOAL-size(words)-size(end)),...end]:[])];
    const endRows=new Map();
    const endOf=goal=>{
      if(endRows.has(goal))return endRows.get(goal);
      const words=[{...text(clean(goal.end).trim(),'loc_repo'),bold:true}],end=goalEnd(goal,0),room=Math.max(1,inner-GOAL-(end.length?size(end)+1:0));
      let rows=wrapAll(words,room);if(rows.length>2)rows=[rows[0],ellipsis(rows[1],room)];
      endRows.set(goal,rows);return rows;
    };
    const saidOf=goal=>clean(goal.said||'').trim();
    const headSize=({goal,at})=>!goal||at>loose?1:(take.GOAL_TWO?endOf(goal).length:1)+(take.GOAL_SAID&&saidOf(goal)?1:0);
    const headRows=({goal,at},boxed)=>{
      const held=boxed?0:routeRows.filter(x=>x.goal===at).length,unseen=Math.min(held,runningRoutes(at)),end=goalEnd(goal||{},unseen,held-unseen);
      if(at>loose)return [{parts:stillRow(goal,goalEnd({},unseen,held-unseen)),action:'popup:GOAL:'+goal.id}];
      const room=Math.max(1,inner-GOAL-(end.length?size(end)+1:0));
      if(!goal)return [{parts:goalLine({...text('GOAL','dim'),bold:true},cut([{...text(t('goal_none','없음'),'loc_repo'),bold:true}],room),end)}];
      const run=runningRoutes(at)+checksIn(at).filter(d=>d.done!==true).length,action='popup:GOAL:'+goal.id;
      const words=[{...text(clean(goal.end).trim(),'loc_repo'),bold:true}],two=take.GOAL_TWO&&endOf(goal).length>1;
      // (with a count at its end the first row holds fewer words: wrapped again, on as many rows as the heading was given)
      const wrapped=two&&held?wrapAll(words,room):null;
      const rows=wrapped?[wrapped[0],wrapped.length>2?ellipsis(wrapped[1],room):wrapped[1]||[]]:two?endOf(goal):[cut(words,room)];
      return [...rows.map((words,i)=>({parts:i?[pad(GOAL),...words]:goalLine(goalMark(run>0),words,end),action})),
        ...(take.GOAL_SAID&&saidOf(goal)?[{parts:[pad(GOAL),text('「','dim'),...cut([text(saidOf(goal),'dim')],Math.max(1,inner-GOAL-4)),text('」','dim')],action}]:[])];
    };
    const goalSize=()=>{
      const shownHeads=heads.slice(0,take.GOAL_HEADS),apart=kept.SHELL||kept.SCHEDULED;
      return shownHeads.reduce((n,h)=>n+headSize(h),0)+(shownHeads.length<heads.length?1:0)
        +(stillRows.length?take.GOAL_STILL?stillRows.length:1:0)
        +(take.GOAL_GAP?Math.max(0,shownHeads.length-1)+(stillRows.length&&shownHeads.length?1:0)+(apart&&shownHeads.length+stillRows.length?1:0):0);
    };
    const goalBlock=()=>{
      const out=[],{blocks,area}=kept.ROUTE&&grouped?routeBlocksByGoal():{blocks:new Map(),area:null},gap=()=>{if(take.GOAL_GAP&&(out.length||content.length>headRowsAt))out.push({parts:[]});};
      heads.slice(0,take.GOAL_HEADS).forEach((head,i)=>{
        if(i)gap();
        out.push(...headRows(head,blocks.has(head.at)));
        if(kept.DISCUSSION)out.push(...discBlock(head.at));
        out.push(...(blocks.get(head.at)||[]).map(row=>({...row,route:true})));
      });
      if(take.GOAL_HEADS<heads.length)out.push({parts:hiddenNote('↓',heads.length-take.GOAL_HEADS)});
      if(stillRows.length&&heads.length)gap();
      if(stillRows.length>1&&!take.GOAL_STILL)out.push({parts:cut([{...text(clean(t('goal_folded','멈춘 목표 {n}')).replace('{n}',String(stillRows.length)),'loc_repo'),role:'goal-words'},text(' ›')],inner),action:'popup:GOAL:still'});
      else out.push(...stillRows.map(({goal})=>({parts:stillRow(goal),action:'popup:GOAL:'+goal.id})));
      if(out.length&&(kept.SHELL||kept.SCHEDULED))gap();
      return {out,area};
    };
    // The sections in order, each with the most rows it takes and its rows at a given count.
    const SECTIONS=[
      {name:'QUESTIONS',on:asked,max:3,head:()=>sectionHead(questionCount?[{...text(questionCount,'g_blocked'),role:'accent'}]:[],summary?.label||'QUESTIONS',
        // (Without the box there is no lower border: the hidden count stands after the name, as MESSAGES' does.)
        hiddenWaits()&&!boxedQuestions()?[text('+'+hiddenWaits(),'loc_repo')]:[]),
        rows:()=>questionRows(),action:'question',groups:model.wait?['wait']:[]},
      {name:'DISCUSSION',on:discussions.length>0,disc:true},
      {name:'ROUTE',on:!!routeTitle,box:true},
      // (its size is the headings' alone: the boxes that stand between them are counted by their own sections above)
      {name:'GOALS',on:grouped,goals:true},
      {name:'SHELL',on:shells.length>0,max:Math.min(shells.length,SHELL_MAX),shell:true},
      {name:'SCHEDULED',on:scheduled.length>0,max:Math.min(scheduled.length,3)},
      {name:'STATUS',on:!!recordStatus,max:0,head:()=>listHeadOf({name:'STATUS',doc:recordStatus,total:Math.max(sentItems(recordStatus).length,listTotalOf(recordStatus))},false),
        rows:()=>[],action:'popup:STATUS'},
      // 12-08 (the person: "아냐 패널에 전부 동등한 위치로 뜨게해"): the memo board, a head as STATUS's; a press opens its popup.
      // 12-09: and its first items under it, five at most, each pressed opening the popup on it (`take.BOARD`: as many as rows are left, below).
      {name:'BOARD',on:!!recordBoard,max:0,head:()=>listHeadOf({name:'BOARD',doc:recordBoard,total:listTotalOf(recordBoard)},false),
        rows:n=>boardItems.slice(0,n).map(boardLine),action:'popup:BOARD',rowAction:i=>'popup:BOARD'+(boardItems[i]?.key?':'+boardItems[i].key:'')},
      {name:'BACKLOG',on:!!recordBacklog,max:recordItems.length,head:()=>listHeadOf({name:'BACKLOG',doc:recordBacklog},false),
        rows:n=>{const shown=recordItems.slice(0,n),days=Math.max(5,...shown.map(x=>dayOf(x).length));return shown.map(item=>backlogLine(item,days));},
        action:'popup:BACKLOG',rowAction:i=>'popup:BACKLOG'+(typeof recordItems[i]?.key==='string'&&recordItems[i].key?':'+recordItems[i].key:'')},
      {name:'MESSAGES',on:messageTotal>0||pastOnly,max:side?MESSAGES_TAB:MESSAGES_MAX,head:()=>messagesHead(take.MESSAGES),rows:n=>messageRows(n),action:'popup:MESSAGES'},
      // (11-20: the head and every record open the MEM popup, the record pressed first on screen: `popup:MEM:<n>`.)
      {name:'MEM',on:memItems.length>0,max:MEM_MAX,head:()=>sectionHead([],'MEM',[],[[]],true),rows:n=>memItems.slice(0,n).flatMap(memRows),action:'popup:MEM'}];
    // The discussion box count and optional rows give way in the ladder below.
    const take={GOAL_GAP:1,GOAL_SAID:1,GOAL_STILL:1,GOAL_TWO:1,GOAL_HEADS:heads.length,SHELL_TAIL:1,SHELL_TWO:SHELL_MAX,DISC_BOXES:discussions.length,DISC_EVIDENCE:1,DISC_MEMBERS:1,DISC_NUMBERS:1,
      DISC_NEXT:1,DISC_DELIVERY:1},kept={};
    for(const s of SECTIONS){take[s.name]=s.max;kept[s.name]=s.on;}
    // 12-08 (the memo board; the person: "아냐 패널에 전부 동등한 위치로 뜨게해", and no part pushes another out): the tab is laid out as it is
    // without BOARD, the frame's rows and every other part alike; BOARD then stands on a row left over (below), else not at all.
    const boardWaits=kept.BOARD;kept.BOARD=false;
    // (the items each part of the lists shows: three at most, given up by `give` below)
    for(const e of lists)take[e.name+'_ITEMS']=e.items.length;
    const listShown=()=>lists.reduce((n,e)=>n+Math.min(take[e.name+'_ITEMS'],e.items.length),0);
    // The lists count only in the second pass (below), once the rest has its rows as it has in a window without them.
    let listsOn=false,keepLists=true;
    const listNeed=()=>listsOn&&keepLists?lists.length+listShown():0;
    // 11-16 (the person: "질문은 이전처럼 그냥 붉은색 블록으로 감싸는게 모양은 제일 나아" / "붉은 바운더리 말이야"): the QUESTIONS
    // section is one thin rounded box again (v4.33.1's, as the route box's line), its name `N QUESTIONS ›` in
    // the top border; the line is the rose where this window has a question to answer, dim otherwise. The rows
    // inside are the section's own, laid out at the box's inner width. Short of rows the two border rows go
    // after the content rows (`keepQuestionBox`), the section standing as it did before.
    // (A section with a wait count and no row to show stays the one head row: an empty box is no box.)
    const boxedQuestions=()=>keepQuestionBox&&kept.QUESTIONS&&((keepSent&&sentSource.length>0)||!!summary||(keepGuide&&!!guide));
    const questionRowsIn=()=>boxedQuestions()?within(questionRows):questionRows();
    const sectionRows=s=>s.name==='QUESTIONS'?questionRowsIn():s.rows(take[s.name]);
    const sectionSize=s=>s.goals?(kept.GOALS?goalSize():0):s.disc?discSize():s.name==='SCHEDULED'?schedSize():s.shell?shellSize():!kept[s.name]?0:s.box?routeBox():(s.name==='QUESTIONS'&&boxedQuestions()?2:1)+sectionRows(s).length;
    const core=top.length-(tabGapAt<0?0:1)-spacers.size-metaGaps.size-optional.size-gitRows.size-extra.size-listRows.size,heldGitRows=[...heldRows].filter(i=>gitRows.has(i)).length;
    let keepTabGap=tabGapAt>=0,keepHeld=true,keepGit=true,keepSpacers=true,keepMetaGap=true,keepOptional=true,keepMulti=true,keepExtra=true,keepQuota=quota.length>0,keepFootRule=true,keepQuestionBox=true;
    // 11-16 (the person: "그 라우트는 다른 하네스도 쓰니까 usage에 3가지를 전부 띄우는게 좋겠어" / "구분줄을 USAGE로 해서 넣자"): the
    // panel's bottom is the USAGE section: its name row (the thin rule above the last row, now named), then
    // one row for each harness (Claude, Codex, OpenCode, Fleet's header order): the harness's name dim, then the
    // windows it reports as the last row showed them. The last of them shares the last row with the gear and
    // the fold button when it fits there, else stands above a row of the buttons alone. Short of rows the
    // other two harnesses' rows go (the last first), then the name row; this window's own harness stays
    // longest (spec rule 59). A backend that sends no `usage` keeps the one row of 5h/7d it had.
    const usageData=Array.isArray(model.usage)?model.usage.filter(u=>u&&typeof u==='object'&&['claude','codex','opencode'].includes(u.harness)):[];
    const usageOn=usageData.length>0;
    if(usageOn)keepQuota=true;
    const ownUsage=usageData.findIndex(u=>u.harness===harness);
    const keepLine=usageData.map(()=>true);
    let keepUsageHead=true;
    const quotaRoom=inner-BUTTONS-1;
    const usageName=u=>clean(u.harness);
    const usageWide=Math.max(0,...usageData.map(u=>measure(usageName(u))));
    // 12-14: the two approved shed orders, both on the producer's kinds (never a label guess).
    // A row fitted on its own keeps the 11-13 design: short period windows (a label reading
    // under a week) first, then model windows from the last (`7d │ fable` at 32 cells). The
    // shared columns keep the 11-27 design: model windows from the last first, then the short
    // periods (5h and 7d stand longest). The weekly periods (a week or more, or no readable
    // length) go last in both, from the last listed (so `7d` outlasts `4w` and `mo`).
    // Period-vs-model itself always comes from the producer's kinds. Items carry
    // {kind, weekly}; the drops are the remaining lists in order.
    const windowWeekly=label=>{const m=/^(\d+(?:\.\d+)?)(s|m|h|d|w|mo|y)$/.exec(label||'');if(!m)return true;return parseFloat(m[1])*{s:1,m:60,h:3600,d:86400,w:604800,mo:2592000,y:31536000}[m[2]]>=604800;};
    const usageDropSequence=(items,modelsFirst)=>{
      const out=[];let left=items.slice();
      const dropAt=at=>{left.splice(at,1);out.push(left.slice());};
      const dropModels=()=>{while(true){const at=left.map(x=>x.kind).lastIndexOf('model');if(at<0)break;dropAt(at);}};
      const dropShort=()=>{while(true){const at=left.findIndex(x=>x.kind==='period'&&!x.weekly);if(at<0)break;dropAt(at);}};
      if(modelsFirst){dropModels();dropShort();}else{dropShort();dropModels();}
      while(true){const at=left.map(x=>!!x.weekly).lastIndexOf(true);if(at<0)break;dropAt(at);}  // the longest last-listed first: 7d stands longest
      return out;
    };
    // One harness's row within `room` cells: the windows from the first, each whole, going in the order they
    // give themselves up (12-14, the person's approved design: period-vs-model from the producer's kinds,
    // never guessed from a label; the reset times, the short period windows, the model windows from the
    // last, the weekly period windows standing longest; the OpenCode row keeps the person's 12-09 order:
    // its short periods go before its reset times). A backend that sends no kinds sheds from the end. A harness with none reported
    // reads `?`. `values` is false where only the name was left.
    // 11-28: back to the order of the design the person approved on 11-13 (`7d │ fable` at 32 cells; the model values go at 26).
    const usageFit=(u,room)=>{
      const parts=painted(u.parts).filter(p=>p&&typeof p==='object'),groups=[];let current=[],sep=null;
      for(const part of parts){if(String(part.text)===' │ '){sep=sep||part;if(current.length)groups.push(current);current=[];}else current.push(part);}
      if(current.length)groups.push(current);
      const name=usageName(u),mark=text(name,'dim'),lead=pad=>[{...mark,role:'harness-name',harness:u.harness},text(' '.repeat(Math.max(1,pad)))];
      const tries=[];
      if(!groups.length)tries.push([text('?','dim')]);
      else{
        const join=gs=>gs.flatMap((g,i)=>i&&sep?[sep,...g]:g);
        const withoutTimes=gs=>gs.map(g=>g.filter(part=>!/^\(↻/.test(String(part.text))));
        const kinds=usageKindsOf(u,groups.length);
        const items=groups.map((g,i)=>({g,kind:kinds?kinds[i]:null}));
        const joinNoTimes=its=>join(withoutTimes(its.map(x=>x.g)));
        if(kinds){
          const decorated=items.map(x=>({...x,weekly:x.kind==='period'&&windowWeekly(x.g.map(p=>String(p.text)).join('').trim().split(/\s+/)[0])}));
          if(u.harness==='opencode'){
            // 12-09 (the person: "usage opencode에서 패널이 비좁으면 잔여시간 말고 5시간을 없애"): the
            // OpenCode row gives up its short period windows first and keeps its reset times longer.
            const noShort=decorated.filter(x=>!(x.kind==='period'&&!x.weekly));
            tries.push(join(items.map(x=>x.g)),join(noShort.map(x=>x.g)),joinNoTimes(noShort));
            for(const rest of usageDropSequence(noShort,false))tries.push(joinNoTimes(rest));
          }else{
            tries.push(join(items.map(x=>x.g)),joinNoTimes(items));
            for(const rest of usageDropSequence(decorated,false))tries.push(joinNoTimes(rest));
          }
        }else{
          // No producer kinds (an older backend): shed from the end, no name guessing.
          tries.push(join(items.map(x=>x.g)),joinNoTimes(items));
          const left=items.slice();
          while(left.length){left.pop();tries.push(joinNoTimes(left));}
        }
      }
      for(const body of tries)for(const pad of inner>=30?[usageWide+1-measure(name),1]:[1]){
        if(groups.length&&!body.length)continue;   // (nothing of its windows left is the name alone, below)
        const row=[...lead(pad),...body];
        if(size(row)<=room)return {row,values:true};
      }
      return {row:cut([{...mark,role:'harness-name',harness:u.harness}],room),values:false};
    };
    const usageLines=()=>keepQuota&&usageOn?usageData.filter((_u,i)=>keepLine[i]):[];
    // 11-27 (the person: "USAGES는 좀 더 이쁘게 행과열을 맞추고"; of the design's two, "USAGE 공통 열"): the harness rows share one set of columns,
    // chosen once for the three of them (whichever of them short rows leave standing: a row that gives way moves no column). The columns are the
    // windows any of the three reports (the windows of time in their order, then the model windows in the order first seen; 11-28, review of
    // #1911: which is which is the producer's `columns`, never guessed from a label), each the same width in every row: its name left, its value
    // right-aligned in four cells (`?` there, dim, where the row reports none: no 0 is made up), and, where some row has its reset time, a time
    // column (`(↻ ?)` where the row has a value and no time), two cells between columns, the names one column. Short of cells the time columns
    // go in every row together, then the windows shed in the 11-27 order (model from the last, short
    // period, weekly — `usageDropSequence(…, true)`; the per-row fit keeps the 11-13 order); where those cannot all
    // stand (or the backend sent no kinds) each row is fitted on its own. The last row is not laid out again beside the buttons: it shares their row where it fits
    // there as it is, else the buttons stand on a row of their own.
    const usageKindsOf=(u,count)=>{const k=Array.isArray(u.columns)?u.columns:null;return k&&k.length===count&&k.every(x=>x==='period'||x==='model')?k:null;};
    const usageGroupsOf=u=>{
      const groups=[];let current=[];
      for(const part of painted(u.parts).filter(p=>p&&typeof p==='object')){if(String(part.text)===' │ '){if(current.length)groups.push(current);current=[];}else current.push(part);}
      if(current.length)groups.push(current);
      const kinds=usageKindsOf(u,groups.length);
      if(!kinds)return null;
      return groups.map((g,i)=>{
        const at=g.findIndex(part=>clean(String(part.text)).trim());
        if(at<0)return null;
        const reset=g.find(part=>/^\(↻/.test(String(part.text)))||null;
        return {label:clean(String(g[at].text)).trim(),kind:kinds[i],labelPart:g[at],pct:g.filter((part,j)=>j>at&&part!==reset),reset};
      }).filter(g=>g&&g.label);
    };
    let usageLaid;
    const usageLayout=()=>{
      if(usageLaid!==undefined)return usageLaid;
      const list=usageData,rows=list.map(usageGroupsOf),periods=[],models=[];
      usageLaid=null;
      if(rows.some(r=>!r))return null;
      // 11-28 (the person, on v4.81.0: "usage에 상태 파악해라 진짜 최악이네"): the columns stand only where every row reports the same windows
      // (the windows of time by name and order, the model windows by name), so no cell is left to fill: a window a harness does not report
      // is never drawn as an unknown `?`. Otherwise each row is fitted on its own, as before 11-27 (its reset times, `│`, the buttons beside it).
      const same=groups=>groups.map(g=>g.kind+' '+g.label).join('\n');
      if(rows.some(groups=>same(groups)!==same(rows[0])))return null;
      for(const groups of rows){
        let prev=-1;
        for(const g of groups){
          if(g.kind==='model'){if(!models.includes(g.label))models.push(g.label);continue;}
          let at=periods.indexOf(g.label);
          if(at<0){at=prev+1;periods.splice(at,0,g.label);}
          prev=at;
        }
      }
      const cols=[...periods.map(label=>[label,'period']),...models.map(label=>[label,'model'])].map(([label,kind])=>{
        const cells=rows.map(groups=>groups.find(g=>g.label===label&&g.kind===kind)||null),shown=cells.filter(Boolean);
        return {label,model:kind==='model',cells,nameW:measure(label),pctW:Math.max(4,...shown.map(g=>size(g.pct))),
          timeW:Math.max(0,...shown.filter(g=>g.reset).map(g=>size([g.reset])))};
      });
      const decorated=cols.map(c=>({...c,kind:c.model?'model':'period',weekly:!c.model&&windowWeekly(c.label)}));
      const tries=[cols.map(c=>({...c,time:c.timeW>0}))];
      tries.push(decorated.map(c=>({...c,time:false})));
      for(const rest of usageDropSequence(decorated,true))tries.push(rest.map(c=>({...c,time:false})));
      const wide=cs=>usageWide+1+cs.reduce((n,c,i)=>n+(i?2:0)+c.nameW+1+c.pctW+(c.time?c.timeW:0),0);
      const chosen=tries.find(cs=>cs.length&&wide(cs)<=inner);
      if(!chosen)return null;
      return usageLaid=new Map(list.map((u,i)=>{
        const name=usageName(u),out=[{...text(name,'dim'),role:'harness-name',harness:u.harness},pad(usageWide+1-measure(name))];
        chosen.forEach((c,k)=>{
          const g=c.cells[i];
          if(k)out.push(pad(2));
          out.push(g?{...g.labelPart,text:c.label+' '}:text(c.label+' ','dim'));
          if(g)out.push(pad(c.pctW-size(g.pct)),...g.pct);else out.push(pad(c.pctW-1),text('?','dim'));
          if(c.time){
            const time=g&&g.reset?[g.reset]:g?[text('(↻ ?)','dim')]:[];
            out.push(...time,pad(c.timeW-size(time)));
          }
        });
        while(out.length&&/^ *$/.test(String(out.at(-1).text)))out.pop();
        return [u,out];
      }));
    };
    // One harness's row: the shared columns' (above), else its own fit within `room`.
    const usageRowOf=(u,room)=>{const laid=usageLayout();return laid&&laid.has(u)?laid.get(u):usageFit(u,room).row;};
    // 11-18 (the person: "패널 제일 하단에 RESOURCES도 띄우자. USAGE 위에 그리고 어떤 세션이 잡고 있는지만 추가로 표시하고"; then, on v4.54.0,
    // "RESOURCE는 세로로 차지하는 공간이 너무 많은데, 이걸 게이지는 없애자 그리고 가로로 나열이 가능하면 가로로 나열을 좀 하자"): RESOURCES stands
    // right above USAGE. One row for each host: its name and `CPU 34%  MEM 61%`. Under it every GPU of the host in its number's order, side by
    // side (`GPU0  93% 21/24G [3b]  GPU1  40% 10/48G`, `GPU2   0%  0/48G` under them: the grid below), onto the next row where they do not fit; one GPU's group is never split
    // between rows. The use is its number, in the level's color. 11-19 (the person: "빈 GPU도 일관성있게 표시해줘. 그냥 0% 0/48GB
    // 이런식으로 해놔. 컬러만 좀 어둡게 하면 되잖아. 0%에"): a GPU nothing runs on has the same group with the sample's own values and no session
    // number, all of it `dim` (the producer paints it so; the host row no longer counts them). The values are the sample the shared producer
    // already took. Short of cells on a host row the name is cut with `…` first (12 cells at least; 12-01, the values stand before the name does), then the values go: MEM, then CPU;
    // short of cells for one GPU's group the memory goes first, then the use, and the session's number stays (who holds the GPU is what the
    // section is for). Short of rows it gives way before everything else: the GPU rows (from the last), the host rows (from the last), so USAGE
    // and the sections above it stand as they did without it; 12-11: the name row then stays as the one-row summary (`resourceHead`), the
    // last of the content to go, so the section no longer comes and goes with the other sections' rows.
    // 11-19 (the person, on v4.59.6's panel: "가로로 길어지면 RESOURCE에 게이지도 넣어주면 좋고"): where the width allows, a GPU's group has a
    // memory gauge (Fleet's VRAM gauge: `GPU0  93% ━━━━━━━━─ 21/24G [3b]`) right before its memory number. The rows come first (the person,
    // 11-18: the section took too many), so the gauge is only what the width has left over: it stands only when the rows are as many as
    // without it and it has 4 cells at least, in the widest width (up to 10) the section has room for, the same for every group. The
    // groups may then stand fewer to a row where that keeps the rows as many (a host of two GPUs on a width for three). The backend draws
    // the gauge at each width (`gauge4` … `gauge10`, the fill and the color are its); the panel only picks one. Not in the forms without
    // the memory, and not on the host rows.
    const resourceData=Array.isArray(model.resources)?model.resources.filter(h=>h&&typeof h==='object'&&Array.isArray(h.host)).slice(0,8):[];
    // 12-11 (the person: "resources도 떴다가 사라졌다가 그러네 애초에"; the design's "한 줄 요약은 끝까지 남김"): the backend's one-row summary
    // (`GPU 3/10 쓰는 중 · [0f]`, `resources_summary`) the head carries once no host row is left (`resourceHead`); `resSummary` is whether it stands.
    const resourceSummary=resourceData.length?painted(model.resources_summary).filter(p=>p&&typeof p==='object'):[];
    let resHosts=resourceData.length,resGpus=Infinity,resSummary=true;
    // 11-19 (the person: "그리고 GPU 표시를 행과 열 간격을 맞춰."): one grid for the whole section, from every host's values. The host rows: the name
    // column as wide as the longest name, each stat (`CPU`, `MEM`) a column with its value right-aligned to the widest. The GPU groups: all the same
    // width, the label left-aligned, the use and the memory right-aligned, the session numbers left-aligned after them (blank where a GPU has none, so
    // the next group keeps its place; the last group of a row is not padded behind), two cells between groups; every row of every host takes as many
    // groups as the widest form lets in one row, so a group and its values stand on the same cells row over row. The form of the groups (the memory,
    // then the use goes) and the stats' columns (MEM, then CPU) are chosen for the section, not per host; the name is cut first (12 cells at least), then the stats go.
    const plainOf=parts=>parts.map(p=>String(p.text)).join('');
    const blank=n=>n>0?[text(' '.repeat(n))]:[];
    const leftIn=(parts,w)=>[...parts,...blank(w-size(parts))];
    const rightIn=(parts,w)=>[...blank(w-size(parts)),...parts];
    const trimEnd=parts=>{const out=[...parts];while(out.length&&/^ *$/.test(String(out.at(-1).text)))out.pop();return out;};
    const grid=(()=>{
      const hosts=resourceData.map(h=>({name:painted(h.host),stats:painted(h.stats).filter(x=>Array.isArray(x)&&x.length).map(painted)}));
      const nameW=Math.max(0,...hosts.map(h=>size(h.name)));
      const cols=[];
      for(const h of hosts)for(const st of h.stats){
        const key=plainOf([st[0]]).trim();let c=cols.find(x=>x.key===key);
        if(!c){c={key,labelW:0,valueW:0};cols.push(c);}
        c.labelW=Math.max(c.labelW,size([st[0]]));c.valueW=Math.max(c.valueW,size(st.slice(1)));
      }
      // The stats kept: the most whose aligned row fits; none left, the names alone (each cut to the row where it is longer).
      // 12-01: the values go before the name does: a name is cut with `…` (to 12 cells at least) before a stat is dropped.
      const statsW=k=>cols.slice(0,k).reduce((n,c)=>n+2+c.labelW+c.valueW,0);
      let kept=cols.length;
      while(kept>0&&Math.min(nameW,12)+statsW(kept)>inner)kept--;
      const nameCol=kept?Math.min(nameW,inner-statsW(kept)):nameW;
      const cells=resourceData.flatMap(h=>painted(h.gpus)).map(g=>({label:painted(g.label),pct:painted(g.pct),mem:painted(g.mem),users:painted(g.users)}));
      const width=k=>Math.max(0,...cells.map(c=>size(c[k])));
      const w={label:width('label'),pct:width('pct'),mem:width('mem'),users:width('users')};
      // One form for every group (0 whole; 1 without the memory; 2 without the use too; 3 the label alone): the first that lets the widest stand alone.
      const parts=f=>[w.label&&'label',f<=1&&w.pct&&'pct',f===0&&w.mem&&'mem',f<=2&&w.users&&'users'].filter(Boolean);
      const full=f=>parts(f).reduce((n,k)=>n+(n?1:0)+w[k],0);
      let form=0;while(form<3&&2+full(form)>inner)form++;
      const perRow=Math.max(1,Math.floor(inner/(full(form)+2)));
      // The gauge: only in the whole form (the memory is there), and only if every GPU has its widths drawn. Of the groups-to-a-row `k` (at most the
      // section's now) that keep the rows as many, the one that gives the gauge the most; none with 4 cells, no gauge (the rows as they were).
      let gauge=0,across=perRow;
      const drawn=cells.length&&w.mem&&resourceData.every(h=>painted(h.gpus).every(g=>painted(g.gauge4).length));
      if(form===0&&drawn){
        const counts=resourceData.map(h=>painted(h.gpus).length),rowsAt=k=>counts.reduce((n,c)=>n+Math.ceil(c/k),0),rows0=rowsAt(perRow);
        for(let k=perRow;k>=1;k--){
          if(rowsAt(k)!==rows0)break;
          const room=Math.min(10,Math.floor(inner/k)-2-full(0)-1);
          if(room>=4&&room>gauge){gauge=room;across=k;}
        }
      }
      if(gauge){w.gauge=gauge;}
      const order=gauge?['label','pct','gauge','mem','users'].filter(k=>w[k]):parts(form);
      return {hosts,nameW:nameCol,cols,kept,w,form,gauge,parts:order,perRow:across};
    })();
    const resourceHostRow=h=>{
      const at=resourceData.indexOf(h),{name,stats}=grid.hosts[at];
      const cells=grid.cols.slice(0,grid.kept).map(c=>{
        const st=stats.find(x=>plainOf([x[0]]).trim()===c.key);
        return st?[...leftIn([st[0]],c.labelW),...rightIn(st.slice(1),c.valueW)]:null;
      });
      let last=cells.length;while(last>0&&!cells[last-1])last--;
      if(!last)return cut(name,inner);   // (no stat to give, or none kept: the name alone, cut to the row)
      return [...leftIn(cut(name,grid.nameW),grid.nameW),...cells.slice(0,last).flatMap((x,i)=>[text('  '),...(x||blank(grid.cols[i].labelW+grid.cols[i].valueW))])];
    };
    // One GPU's group: the same columns for every GPU (see above); `end` leaves a group last on its row without its trailing blanks.
    const resourceGpuGroup=(g,end)=>{
      const c={label:painted(g.label),pct:painted(g.pct),mem:painted(g.mem),users:painted(g.users),gauge:grid.gauge?painted(g['gauge'+grid.gauge]):[]},{w}=grid;
      const out=[];
      for(const k of grid.parts){
        if(out.length)out.push(text(' '));
        out.push(...(k==='label'||k==='users'||k==='gauge'?leftIn(c[k],w[k]):rightIn(c[k],w[k])));
      }
      return end?trimEnd(out):out;
    };
    // The host's GPU rows: `perRow` groups each (the section's), two cells in, two cells between.
    const resourceGpuRows=h=>{
      const gpus=painted(h.gpus);
      // 12-11 (the design: "GPU 값을 읽지 못한 호스트는 `?` 칸 대신 그 까닭 한 마디"): a host whose GPU values were not read has, in its GPUs'
      // place, its one word why (and the sessions that hold its GPUs where the sample knows them) on the row under it (`note`).
      if(!gpus.length&&painted(h.note).length)return [cut([text('  '),...painted(h.note)],inner)];
      const rows=[];
      for(let i=0;i<gpus.length;i+=grid.perRow){
        const row=gpus.slice(i,i+grid.perRow).flatMap((g,j,all)=>[text('  '),...resourceGpuGroup(g,j===all.length-1)]);
        rows.push(row);
      }
      return rows.map(r=>cut(r,inner));
    };
    // 11-27 (the person: "RESOURCES는 기본값을 접은것으로 두고 그때는 서버별로 1줄로만 뜨는 형식으로 좀 고쳐보자"; of the design's two, "세션 먼저"): the
    // section stands folded unless the person opened it: one row a host, its name then the fields the backend summed up (`brief`: `GPU 2/4`,
    // the sessions that hold them, `max 92%`, `CPU 34%`, `MEM 61%`), as many as fit from the first, one cell apart (`atlas GPU 2/4 [4f][b2]
    // max 92%`). A press on the RESOURCES head opens the rows above as they stood and folds them again (`resources`; the host keeps which, for
    // this window only: a new panel stands folded). A backend that sends no summary draws the open rows.
    // (11-28, review of #1911: only a section that can fold has the press; a backend that sends no summary draws it open, nothing to turn.)
    // 12-08 (the person: "그 resources 부분에 GPU 사용량을 좀 더 상세히 표시하도록 다시 고쳐줘."; of the design's three, "접힌 줄을 GPU마다로"):
    // folded, a host with GPUs is its name, then one group a GPU in its number's order: the number, the use, the memory and, on a busy GPU,
    // the sessions that hold it (`server1  0  0%  0/48G       1 63%  9/48G [3b]`); `GPU 2/4`, `max`, CPU and MEM stand in the open rows
    // only. One grid for the folded section: the name column as wide as the longest name drawn so, every group the same width (the number,
    // the use and the memory right-aligned, the sessions left-aligned after them, blank where a GPU has none), two cells apart, so a group
    // stands on the same cells on every row of every host. Short of cells the groups left go onto the next rows, in by the name column (the
    // first group's cells), as many on each; a group is never split, and the last of a row leaves its blanks off. A GPU nothing runs on is
    // all `dim` (the backend paints it so, as for the open rows); a use or a memory not observed is a dim `?`, never a value. A host with no
    // GPU, or one whose backend sends no GPU number (`num`), keeps the summary row above. The further rows take only rows that stand empty
    // in every tab (`resourceMore`, below), so nothing else in the panel moves for them; short of rows they go first (from the last host's),
    // then the host rows, as before.
    // 12-09 (the design's "GPU 2장 서버는 지금처럼 서버당 한 줄", kept before the columns: one long value of one host made every host two
    // rows): a GPU several sessions hold shows the first and how many more, dim (`[9c]+1`; the open rows show them all), and the section's
    // widths count that. A host whose row does not fit in them stands on one row in its own widths (each group as it reads, the name in the
    // section's column where that fits, else in its own); only a host that does not fit so either goes onto further rows, as above.
    const resourceFoldable=resourceData.length>0&&resourceData.every(h=>Array.isArray(h.brief));
    const resourceFolded=!resourcesOpen&&resourceFoldable;
    const briefGpus=h=>{const gpus=painted(h.gpus);return gpus.length&&gpus.every(g=>painted(g.num).length)?gpus:null;};
    const briefGrid=(()=>{
      const hosts=resourceData.filter(briefGpus);
      if(!hosts.length)return null;
      const known=parts=>parts.length?parts:[text('?','dim')];
      const many=parts=>parts.length>1?[parts[0],text('+'+(parts.length-1),'dim')]:parts;
      const cell=g=>({num:painted(g.num),pct:known(painted(g.pct)),mem:known(painted(g.mem)),held:many(painted(g.held))});
      const cells=hosts.flatMap(briefGpus).map(cell);
      const widest=k=>Math.max(0,...cells.map(c=>size(c[k])));
      const w={num:widest('num'),pct:widest('pct'),mem:widest('mem'),held:widest('held')};
      const group=w.num+1+w.pct+1+w.mem+(w.held?1+w.held:0);
      // The name is cut with `…` (to 12 cells at least) only where a group would not stand beside it.
      const nameW=Math.max(0,...hosts.map(h=>size(painted(h.host))));
      const nameCol=nameW+2+group<=inner?nameW:Math.min(nameW,Math.max(12,inner-2-group));
      return {cell,w,group,nameCol};
    })();
    const briefGroup=(c,end)=>{
      const {w}=briefGrid;
      const out=[...rightIn(c.num,w.num),text(' '),...rightIn(c.pct,w.pct),text(' '),...rightIn(c.mem,w.mem),...(w.held?[text(' '),...leftIn(c.held,w.held)]:[])];
      return end?trimEnd(out):out;
    };
    // A host's folded rows: the first with its name, then the ones its groups went onto, the same number of groups on each (the most whose
    // every row fits, the last group of a row without its blanks; at least one).
    const resourceBriefRows=h=>{
      const gpus=briefGpus(h);
      if(!gpus||!briefGrid)return [resourceBriefRow(h)];
      const {cell,group,nameCol}=briefGrid,cells=gpus.map(cell);
      const rowsOf=k=>Array.from({length:Math.ceil(cells.length/k)},(_,r)=>cells.slice(r*k,r*k+k));
      const fits=on=>nameCol+(on.length-1)*(2+group)+2+size(briefGroup(on.at(-1),true))<=inner;
      let k=cells.length;while(k>1&&!rowsOf(k).every(fits))k--;
      if(k<cells.length){
        const name=painted(h.host),own=cells.flatMap(c=>[text('  '),...c.num,text(' '),...c.pct,text(' '),...c.mem,...(c.held.length?[text(' '),...c.held]:[])]);
        for(const col of [nameCol,Math.min(nameCol,size(name))])if(col+size(own)<=inner)return [[...leftIn(cut(name,col),col),...own]];
      }
      return rowsOf(k).map((on,r)=>cut([...(r?blank(nameCol):leftIn(cut(painted(h.host),nameCol),nameCol)),
        ...on.flatMap((c,j)=>[text('  '),...briefGroup(c,j===on.length-1)])],inner));
    };
    const resourceBriefRow=h=>{
      const name=painted(h.host);
      if(size(name)>inner)return cut(name,inner);
      const fields=painted(h.brief).filter(x=>Array.isArray(x)&&x.length).map(painted).filter(f=>f.length);
      // 12-11: a host whose GPU values were not read (`note`) stands in the folded grid's name column, its one word why where the other hosts'
      // first group starts (`host-a    읽기 못 함(드라이버)`), where that fits; a host with no GPU keeps its row as it was.
      const col=painted(h.note).length&&briefGrid&&fields.length&&briefGrid.nameCol+2+size(fields[0])<=inner?briefGrid.nameCol+1:0;
      const out=col?leftIn(cut(name,briefGrid.nameCol),col):[...name];
      for(const field of fields){
        if(size(out)+1+size(field)>inner)break;
        out.push(text(' '),...field);
      }
      return out;
    };
    const resourceLines=()=>{
      const out=[];let room=resGpus;
      resourceData.slice(0,resHosts).forEach(h=>{
        const [first,...more]=resourceFolded?resourceBriefRows(h):[resourceHostRow(h),...resourceGpuRows(h)];
        out.push(first);
        for(const line of more){if(room<=0)break;out.push(line);room--;}
      });
      return out;
    };
    // (12-11: with no host row left, the head carries the summary two cells after the name, cut with `…` where the row is shorter.)
    const resourceHead=()=>{
      if(resHosts>0||!resourceSummary.length)return sectionHead([],'RESOURCES',[],[[]],false);
      const after=[text(' '),...resourceSummary];
      return sectionHead([],'RESOURCES',after,[[]],false,false,[cut(after,inner-size([text('RESOURCES')])-1)]);
    };
    const resourceCount=()=>!side?0:resHosts>0?1+resourceLines().length:resSummary&&resourceSummary.length?1:0;
    const resourceGpuTotal=()=>resourceFolded?0:resourceData.reduce((n,h)=>n+resourceGpuRows(h).length,0);
    // (12-08: folded, the rows the shown hosts' groups went onto, beyond each host's first.)
    const resourceMore=()=>resourceData.slice(0,resHosts).reduce((n,h)=>n+resourceBriefRows(h).length-1,0);
    // The last row beside the buttons: that harness's row when its values fit there.
    const usageShared=u=>{if(!u)return false;const laid=usageLayout();return laid&&laid.has(u)?size(laid.get(u))<=quotaRoom:usageFit(u,quotaRoom).values;};
    const footBase=()=>{
      if(usageOn){const list=usageLines();return list.length?(keepUsageHead?1:0)+list.length-1+(usageShared(list.at(-1))?0:1):0;}
      // (12-02: with tabs a backend that sends no usage draws no thin rule: MESSAGES and MEM stand in some tabs only, and the rule would move RESOURCES.)
      return side&&keepFootRule&&!view.tabs&&(kept.MESSAGES||kept.MEM)?1:0;
    };
    const footRule=()=>footBase()+resourceCount();
    // 11-16 (the person: "MEM과 가장 하단을 구분하는 줄이 필요"): beside the native area a thin rule (a section
    // head's rule, its color) parts the bottom sections (MESSAGES, MEM) from the last row (5h/7d, the gear and
    // the fold button); short of rows it goes before any content row.
    // The steps below ask how many rows what now stands takes, most of them over a state asked about before, and a section's rows are laid out
    // whole to be counted: each state is counted once a draw, the frame's rows and the middle's (every section but QUESTIONS) apart. (`choices()`
    // names the whole state, as `restore` needs it to; the lists' two are added.)
    const stateRows=new Map();
    const rowsNow=()=>{
      const stands=choices()+listsOn+keepLists;let taken=stateRows.get(stands);
      if(!taken){
        const sizes=middle=>SECTIONS.reduce((n,s)=>n+((s.name!=='QUESTIONS')===middle?sectionSize(s):0),0);
        taken={middle:listNeed()+sizes(true),frame:core+(keepTabGap?1:0)+(keepExtra?extra.size:0)+(keepGit?gitRows.size-(keepHeld?0:heldGitRows):0)+(keepSpacers?spacers.size:0)
          +(keepMetaGap?metaGaps.size:0)+(keepOptional?optional.size:0)+sizes(false)+footRule()+1};
        stateRows.set(stands,taken);
      }
      return taken;
    };
    const need=()=>{const taken=rowsNow();return taken.frame+taken.middle;};
    const budget=rows;
    // Short of rows (spec rule 34 (b), 11-15): the empty rows, the rule above the last row (11-16) and a
    // value's further rows first (a route title's second row too); then MEM and the question step down
    // (MEM to two rows, the question's action row; MEM to one row, the question's second row and the guide
    // line); then the structural rows; then every message takes its one-row form (11-16, v4.36.4's places
    // and order: a body keeps its one row, then the one-row form, then fewer messages). Then the route
    // box's own steps (v4.36.4, spec rules 38, 48 (c)): every route's context row folds into its
    // first row and, in the same step, its workers take one row each; the workers go (the kind row counts
    // them); the kind rows go; every route takes one row; then fewer messages show, down to one; the box
    // shows fewer routes and scrolls in place, down to one. Then Git, then the route box (v4.36.4's place
    // for it: before the running jobs), then the running jobs; then MEM gives its row, then its name, then
    // MESSAGES the same; QUESTIONS keeps its head and first row to the last; 5h/7d last of all. A step that
    // freed more than it had to gives its rows back, the most important first.
    const gave=[];
    // `family`: steps given in a priority order and given back in it (review follow-up 1): once one of them cannot be given back the
    // ones less important than it stay given, so a taller panel never shows less of the more important one.
    // 12-01 (panel tabs): with tabs the frame (the head, QUESTIONS, the bottom) gives way as though the middle took `view.middle` rows,
    // whatever the tab shows, so it stands on the same rows in every tab; the middle's steps then fit what the tab shows in what is left.
    // (Which a step is, the step itself tells: one that leaves the frame's rows as they are is the middle's.) 12-02 (review of
    // the tabs: a frame step given back by `need` came back where the tab's middle was short and not where it was long): so with tabs the ladder
    // runs twice, first the frame's steps, given and given back by `frameNeed` alone, then the middle's, by `need`. Without tabs it runs once.
    const middleNeed=()=>rowsNow().middle;
    const frameNeed=()=>rowsNow().frame+view.middle;
    let overBudget=()=>need()>budget,middlePhase=false;
    const give=(can,apply,undo,family=null)=>{
      if(!view.tabs){while(need()>budget&&can()){apply();gave.push({undo,family});}return;}
      while(overBudget()&&can()){
        const was=choices(),rows=rowsNow().frame;apply();
        if((rowsNow().frame===rows)!==middlePhase){restore(was);break;}
        gave.push({undo,family});
      }
    };
    const lowest=['MEM','MESSAGES','BACKLOG','STATUS'];
    // RESOURCES gives way first (it is the newest and the least needed of the bottom's sections): the GPU rows, then the host rows. (12-11: its
    // head then carries the one-row summary, which stays to the end: it goes last of the content, before 5h/7d only.)
    const choices=()=>JSON.stringify([keepSpacers,keepMulti,keepMetaGap,keepGit,keepOptional,keepQuota,titles,keepGuide,keepSent,take,kept,
      keepNow,keepWorkers,keepPlace,twoRows,routeLimit,messageOne,keepFootRule,keepQuestionBox,keepUsageHead,keepLine,keepRouteRule,keepBoxEnd,resHosts,resGpus,keepCalled,keepExtra,keepHeld,memTwo,msgTwo,resSummary,keepTabGap]);
    // The give-back's restore: the way back to a state `choices()` recorded.
    const restore=json=>{const v=JSON.parse(json);[keepSpacers,keepMulti,keepMetaGap,keepGit,keepOptional,keepQuota,titles,keepGuide,keepSent]=v;
      Object.assign(take,v[9]);Object.assign(kept,v[10]);[keepNow,keepWorkers,keepPlace,twoRows,routeLimit,messageOne,keepFootRule,keepQuestionBox,keepUsageHead]=v.slice(11,20);keepLine.splice(0,keepLine.length,...v[20]);keepRouteRule=v[21];[keepBoxEnd,resHosts,resGpus,keepCalled,keepExtra,keepHeld,memTwo,msgTwo,resSummary,keepTabGap]=v.slice(22,32);};
    resGpus=resourceGpuTotal();
    const ladder=()=>{
    give(()=>side&&resHosts>0&&resGpus>0,()=>{resGpus--;},()=>{resGpus++;});
    give(()=>side&&resHosts>0,()=>{resHosts--;},()=>{resHosts++;});
    give(()=>keepTabGap,()=>{keepTabGap=false;},()=>{keepTabGap=true;});
    give(()=>keepSpacers,()=>{keepSpacers=false;},()=>{keepSpacers=true;});
    if(!usageOn)give(()=>!!footBase(),()=>{keepFootRule=false;},()=>{keepFootRule=true;});
    // (12-01: a route title's second rows, the middle's, give way on their own, just before the head's further rows, `keepExtra`, the frame's;
    // they come back only after the route's NOW rows, as the route steps below do.)
    // (12-24: the headings' own rows before any box's.)
    give(()=>kept.GOALS&&take.GOAL_GAP>0,()=>{take.GOAL_GAP=0;},()=>{take.GOAL_GAP=1;},'goals');
    give(()=>kept.GOALS&&take.GOAL_SAID>0,()=>{take.GOAL_SAID=0;},()=>{take.GOAL_SAID=1;},'goals');
    give(()=>kept.GOALS&&take.GOAL_TWO>0,()=>{take.GOAL_TWO=0;},()=>{take.GOAL_TWO=1;},'goals');
    // (12-14: SCHEDULED gives way before SHELL's tail: its rows go one by one, then its head.)
    give(()=>kept.SCHEDULED&&take.SCHEDULED>1,()=>{take.SCHEDULED--;},()=>{take.SCHEDULED++;},'route');
    give(()=>kept.SCHEDULED&&take.SCHEDULED>0,()=>{take.SCHEDULED=0;},()=>{take.SCHEDULED=1;},'route');
    // (12-14 R3: short of rows the whole SCHEDULED section yields, head included,
    // before SHELL gives up anything — a reservation never crowds out a live command.)
    give(()=>kept.SCHEDULED,()=>{kept.SCHEDULED=false;},()=>{kept.SCHEDULED=true;},'route');
    give(()=>kept.SHELL&&shellTail()>0,()=>{take.SHELL_TAIL=0;},()=>{take.SHELL_TAIL=1;},'route');
    // (12-09: one second row a step, the last command's first.)
    give(()=>kept.SHELL&&shellTwos()>0,()=>{take.SHELL_TWO=shellTwos()-1;},()=>{take.SHELL_TWO++;},'route');
    give(()=>kept.SHELL&&take.SHELL>1,()=>{take.SHELL--;},()=>{take.SHELL++;},'route');
    give(()=>kept.SHELL&&take.SHELL>0,()=>{take.SHELL=0;},()=>{take.SHELL=1;},'route');
    // (12-29: then the still goals' rows but one, the last before a box of a goal being worked on gives anything.)
    give(()=>kept.GOALS&&take.GOAL_STILL>0&&stillRows.length>1,()=>{take.GOAL_STILL=0;},()=>{take.GOAL_STILL=1;},'goals');
    give(()=>keepMulti,()=>{keepMulti=false;},()=>{keepMulti=true;},'route');
    give(()=>keepExtra,()=>{keepExtra=false;},()=>{keepExtra=true;});
    // 11-20 (the person: "MESSAGE, MEM은 좀 더 세로길이 따라서 과감하게 표시 줄을 줄여버려 1~2줄 수준으로"): MEM and MESSAGES are the first
    // sections to go down, before QUESTIONS or the route box give up a row. The messages take their one-row form (a record is
    // one row already), then MEM shows two records and MESSAGES two messages, then one of each (`+N` on the MESSAGES head counts the rest): from six
    // rows down to two rows, then one, each.
    give(()=>kept.MESSAGES&&!messageOne,()=>{messageOne=true;},()=>{messageOne=false;});
    // 12-02 (records tab): what it shows beyond the three one-row records and three BACKLOG items gives way first: MEM's second rows (the oldest
    // record's first), then MEM's fifth and fourth records, then BACKLOG's; from there the steps are as they were.
    give(()=>kept.MEM&&memTwo>0,()=>{memTwo--;},()=>{memTwo++;});
    give(()=>kept.MEM&&take.MEM>3,()=>{take.MEM--;},()=>{take.MEM++;});
    give(()=>kept.BACKLOG&&take.BACKLOG>3,()=>{take.BACKLOG--;},()=>{take.BACKLOG++;});
    // (12-02, requests tab: MESSAGES the same way, its second rows, the oldest message's first, then its fifth and fourth messages.)
    give(()=>kept.MESSAGES&&msgTwo>0,()=>{msgTwo--;},()=>{msgTwo++;});
    give(()=>kept.MESSAGES&&take.MESSAGES>3,()=>{take.MESSAGES--;},()=>{take.MESSAGES++;});
    give(()=>kept.MEM&&take.MEM>2,()=>{take.MEM--;},()=>{take.MEM++;});
    give(()=>kept.MESSAGES&&take.MESSAGES>2,()=>{take.MESSAGES--;},()=>{take.MESSAGES++;});
    give(()=>kept.MEM&&take.MEM>1,()=>{take.MEM--;},()=>{take.MEM++;});
    give(()=>kept.MESSAGES&&take.MESSAGES>1,()=>{take.MESSAGES--;},()=>{take.MESSAGES++;});
    // Once the main sections need to fold, REPO keeps its buttons. Rows freed by folding a box can go back to MESSAGES or MEM.
    if(lists.length&&need()>budget)keepLists=false;
    // QUESTIONS (11-28): the extra waits' rows (the third, then the second), then the guide line.
    give(()=>!!summary&&Math.min(titles,(summary.waits||[]).length)>1,()=>{titles=Math.min(titles,summary.waits.length)-1;},()=>{titles++;});
    give(()=>keepGuide&&!!guide,()=>{keepGuide=false;},()=>{keepGuide=true;});
    give(()=>keepMetaGap,()=>{keepMetaGap=false;},()=>{keepMetaGap=true;});
    // (11-16: the QUESTIONS box's two border rows go after its content rows above, before the structural rows below.)
    give(()=>kept.QUESTIONS&&keepQuestionBox,()=>{keepQuestionBox=false;},()=>{keepQuestionBox=true;});
    // The box comes back with its context rows only while the workers stand.
    // The unit rows a worker's calls add are the first of the route's rows to go.
    give(()=>anyCalled&&keepCalled,()=>{keepCalled=false;},()=>{keepCalled=true;},'route');
    give(()=>keepBoxEnd,()=>{keepBoxEnd=false;},()=>{keepBoxEnd=true;},'route');
    // The box comes back with its NOW rows only while the workers stand.
    give(()=>keepNow,()=>{keepNow=false;},()=>{if(keepWorkers||!anyWorkers)keepNow=true;},'route');
    give(()=>anyWorkers&&keepWorkers&&!keepNow,()=>{keepWorkers=false;},()=>{keepWorkers=true;},'route');
    give(()=>keepPlace,()=>{keepPlace=false;},()=>{keepPlace=true;},'route');
    give(()=>twoRows,()=>{twoRows=false;},()=>{twoRows=true;},'route');
    // 12-16: after the requests' two-row form, shorten the discussion boxes down to the three rows
    // the one-row REQUESTS box also needs. The next turn gives way before a delivery warning.
    const discHas=kind=>discussions.slice(0,discShown()).some(d=>discRowsOf(d).some(r=>r.kind===kind));
    give(()=>kept.DISCUSSION&&take.DISC_EVIDENCE>0&&discussions.some(d=>discRowsOf(d).some(r=>r.kind==='evidence')),()=>{take.DISC_EVIDENCE=0;},()=>{take.DISC_EVIDENCE=1;},'disc');
    give(()=>kept.DISCUSSION&&take.DISC_MEMBERS>0&&discussions.some(d=>discRowsOf(d).some(r=>r.kind==='member')),()=>{take.DISC_MEMBERS=0;},()=>{take.DISC_MEMBERS=1;},'disc');
    give(()=>kept.DISCUSSION&&take.DISC_NUMBERS>0,()=>{take.DISC_NUMBERS=0;},()=>{take.DISC_NUMBERS=1;},'disc');
    give(()=>kept.DISCUSSION&&take.DISC_BOXES>1,()=>{take.DISC_BOXES--;},()=>{take.DISC_BOXES++;},'disc');
    // routeLimit in one calculation, not one give() per route: each step's need() re-ran
    // routeWindows over every route, so fitting grew with the square of the route count.
    // need() only shrinks as routeLimit falls (window sums slide), so the limit the loop
    // reached is the largest fitting one; find it by binary search and record the same
    // give-back entries. In the tabs frame pass routeLimit is a middle step whose give()
    // restored on its first try, so it is skipped here too.
    if(routeLimit>1&&!(view.tabs&&!middlePhase)){
      const startLimit=routeLimit,fits=limit=>{routeLimit=limit;return need()<=budget;};
      if(!fits(startLimit)){
        let finalLimit=1;
        if(fits(1)){let lo=1,hi=startLimit;
          while(hi-lo>1){const mid=(lo+hi)>>1;if(fits(mid))lo=mid;else hi=mid;}
          finalLimit=lo;}
        for(let i=startLimit-finalLimit;i>0;i--)gave.push({undo:()=>{routeLimit++;},family:null});
        routeLimit=finalLimit;
      }
    }
    give(()=>kept.ROUTE&&routeRule(),()=>{keepRouteRule=false;},()=>{keepRouteRule=true;});
    give(()=>keepGit,()=>{keepGit=false;},()=>{keepGit=true;});
    // 11-20 (the person: "NOW·QUESTIONS·ROUTE가 MESSAGES·MEM보다 먼저 자리를 받게"): MESSAGES and MEM give their last rows (their
    // rows, then their heads; the USAGE rows after MEM as before) before the route box goes; the running jobs after it.
    for(const name of lowest){
      give(()=>kept[name]&&take[name]>0,()=>{take[name]--;},()=>{take[name]++;});
      give(()=>kept[name],()=>{kept[name]=false;},()=>{kept[name]=true;});
      // 11-16: USAGE gives way after MEM does: the harnesses that are not this window's (the last first), then its name row.
      if(name==='MEM'&&usageOn){
        for(let i=usageData.length-1;i>=0;i--)if(i!==ownUsage)give(()=>keepLine[i],()=>{keepLine[i]=false;},()=>{keepLine[i]=true;});
        give(()=>keepUsageHead,()=>{keepUsageHead=false;},()=>{keepUsageHead=true;});
      }
    }
    // (Its head comes back only beside a route box that stands, or with none to stand: never in the place of the route box.)
    give(()=>kept.SHELL,()=>{kept.SHELL=false;},()=>{kept.SHELL=kept.ROUTE||!routeTitle;},'route');
    // (12-16: the discussion boxes go after REQUESTS, and REQUESTS never comes back where they cannot: one family.)
    give(()=>kept.DISCUSSION&&take.DISC_NEXT>0&&discHas('next'),()=>{take.DISC_NEXT=0;},()=>{take.DISC_NEXT=1;},'disc');
    give(()=>kept.DISCUSSION&&take.DISC_DELIVERY>0&&discHas('delivery'),()=>{take.DISC_DELIVERY=0;},()=>{take.DISC_DELIVERY=1;},'disc');
    give(()=>kept.ROUTE,()=>{kept.ROUTE=false;},()=>{kept.ROUTE=true;},'boxes');
    give(()=>kept.DISCUSSION,()=>{kept.DISCUSSION=false;},()=>{kept.DISCUSSION=true;},'boxes');
    give(()=>take.GOAL_HEADS>1,()=>{take.GOAL_HEADS--;},()=>{take.GOAL_HEADS++;},'goals');
    give(()=>keepOptional,()=>{keepOptional=false;},()=>{keepOptional=true;});
    give(()=>keepSent&&sentRows.length>0,()=>{keepSent=false;},()=>{keepSent=true;});
    // (12-11: RESOURCES' one-row summary, kept while anything else above could give a row.)
    give(()=>side&&resHosts===0&&resSummary&&resourceSummary.length>0,()=>{resSummary=false;},()=>{resSummary=true;});
    // (11-16: this window's own usage row beside the buttons costs no row, so it stays while no other usage row is left to give.)
    give(()=>keepQuota&&(!usageOn||footRule()>0),()=>{keepQuota=false;},()=>{keepQuota=true;});
    };
    const giveBack=()=>{
      const stuck=new Set();
      for(const {undo,family} of gave.splice(0).reverse()){
        if(family&&stuck.has(family))continue;
        const was=choices();undo();
        if(overBudget()){if(family)stuck.add(family);restore(was);}
      }
    };
    const untouched=choices();
    const frameLadder=gap=>{
      restore(untouched);keepTabGap=gap&&tabGapAt>=0;
      if(view.tabs){middlePhase=false;overBudget=()=>frameNeed()>budget;ladder();giveBack();overBudget=()=>need()>budget;middlePhase=true;}
    };
    // 12-02 (the person, on the work tab's route box falling to one row a route with empty rows left in a low window: "낮은 창에서 3줄을 내줌"):
    // the frame's three rows without a word (the empty row under the tab row, the rule under REPO, the GIT row's held place) give way to the middle
    // where that lets the work tab's middle stand larger. The work tab's ladder, run without and with them, decides it; another tab asks the work
    // tab (`fromTab`), so the frame stays alike in every tab. Where the middle stands whole nothing changes. (12-02, the work tab's boxes: the requests
    // stand in the requests tab alone, so any tab's middle standing larger gives them: each tab decides for itself and asks the others.)
    // 12-22 (the empty row over the tab row, `keepTabGap`): the frame is laid out with it and, where the tab row's rule would give way (`gives`), again
    // without it, so that row never costs another; the other tabs are asked about the layout at hand only, and each answer is kept, so the same
    // screen drawn again asks no other tab.
    const bare=()=>{keepSpacers=keepMetaGap=keepHeld=false;};
    let key,spare=false,gives=false;
    const ask=()=>{
      if(key===undefined){key=null;try{key=JSON.stringify([{...arguments[0],frame:0},summary,typeof sent==='function'?sent():0,new Date().getFullYear()]);}catch{}}
      if(key===null||yielded.key!==key||yielded.measure!==cellWidth)yielded={key,measure:cellWidth};
      const gap=keepTabGap,said=gap?'withGap':'without';
      yielded[said]??=TABS.some(t=>t!==view.tab&&render({...arguments[0],tab:t,height},gap?'gap':true));
      return yielded[said];
    };
    const layOut=gap=>{
      frameLadder(gap);
      const atFrame=choices(),whole=middleNeed();
      spare=view.tabs&&(keepSpacers||keepMetaGap||keepGit&&heldGitRows>0);
      // (12-08: a tab asked for its empty rows lays the frame out as the tab that asks did, `gives` and all.)
      gives=fromTab?.room?spare&&fromTab.gives:spare&&!fromTab&&ask();
      if(gives)bare();
      ladder();giveBack();
      if(spare&&!gives&&!fromTab?.room&&middleNeed()<whole){
        const shown=middleNeed(),laid=choices();restore(atFrame);bare();ladder();giveBack();
        gives=middleNeed()>shown;if(!gives)restore(laid);
      }
      return !!gives;
    };
    // 12-16 (the review of #2530): a direction box the rows could not hold does not stand, and its route goes back to the route rows, its line
    // and its press as they were; the layout is made again with the boxes it drew. The routes of the checks without a box must then stand in
    // the route box's window, else one box fewer; with none the layout is the one before the boxes, so no check is lost by them (fewer each
    // time, so it ends).
    const boxesHeld=()=>{
      if(!view.tabs||view.tab!=='work'||!discussions.length)return null;
      const drawn=kept.DISCUSSION?Math.min(take.DISC_BOXES,discussions.length):0;
      if(drawn<discussions.length)return drawn;
      const lined=new Set(routeRows.map(x=>x.action));
      const rest=(view.directions||[]).slice(drawn).map(d=>'popup:ROUTE:'+d.id).filter(a=>lined.has(a));
      if(rest.length){
        const scrolling=routeLimit<routeRows.length,offset=scrolling?Math.max(0,Math.min(routeRows.length-routeLimit,Math.trunc(Number(routeScroll)||0))):0;
        const seen=new Set(kept.ROUTE?routeOrder().slice(offset,offset+routeLimit).map(x=>x.action):[]);
        if(rest.some(a=>!seen.has(a)))return drawn-1;
      }
      return null;
    };
    // (asked by another tab: `true` about the layout without that row, `'gap'` about the one with it.)
    if(fromTab===true||fromTab==='gap'){
      const gives=layOut(fromTab==='gap'),fewer=boxesHeld();
      return fewer===null?gives:render({...arguments[0],directionBoxes:fewer},fromTab);
    }
    layOut(fromTab?.room?fromTab.gap:true);
    let boxes=boxesHeld();
    if(boxes!==null)return render({...arguments[0],directionBoxes:boxes},fromTab);
    if(keepTabGap&&!keepSpacers){
      layOut(false);boxes=boxesHeld();
      if(boxes!==null)return render({...arguments[0],tabGap:false,directionBoxes:boxes},fromTab);
    }
    // 11-22 (the person's STATUS and BACKLOG lists under REPO; one rule): the lists are the first to give way and nothing else gives way for them. The rest stands as it stands
    // in a window without them (the layout above); the lists take the empty rows and, short of those, rows MESSAGES and MEM fold (both keep their head and one row), in this order:
    // the empty rows, the BACKLOG items (3, 2, 1, none: only the empty rows are theirs), MESSAGES and MEM folding, the STATUS items (they may stand on what was folded), then the two heads
    // together (a fold that frees several rows at once and leaves empty ones is no reason to leave the BACKLOG items short: they stand on those again), where the REPO row ends in the two buttons and everything else is the window's own (what was folded unfolds).
    if(lists.length>0&&keepLists){
      listsOn=true;
      const own=[keepSpacers,messageOne,take.MEM,take.MESSAGES];
      const steps=[[()=>keepSpacers,()=>{keepSpacers=false;}],
        [()=>take.BACKLOG_ITEMS>0,()=>{take.BACKLOG_ITEMS--;}],
        [()=>kept.MESSAGES&&!messageOne,()=>{messageOne=true;}],
        [()=>kept.MEM&&take.MEM>2,()=>{take.MEM--;}],
        [()=>kept.MESSAGES&&take.MESSAGES>2,()=>{take.MESSAGES--;}],
        [()=>kept.MEM&&take.MEM>1,()=>{take.MEM--;}],
        [()=>kept.MESSAGES&&take.MESSAGES>1,()=>{take.MESSAGES--;}],
        [()=>take.STATUS_ITEMS>0,()=>{take.STATUS_ITEMS--;}]];
      const backlogFull=take.BACKLOG_ITEMS;
      for(const [can,apply] of steps)while(need()>budget&&can())apply();
      if(need()>budget){keepLists=false;[keepSpacers,messageOne,take.MEM,take.MESSAGES]=own;}
      // A fold can free several rows at once and leave empty ones: the BACKLOG items stand on them again (up to what they were, and the STATUS items stand already).
      else while(need()<budget&&take.BACKLOG_ITEMS<backlogFull)take.BACKLOG_ITEMS++;
    }
    // 11-26 (panel B; the person: "나머지는 일단 그대로"): beside the native area every row above is allotted as it was before B (the GIT row's place,
    // STATUS's and BACKLOG's first items and each message's second row counted, `heldRows`), so no other part of the panel stands elsewhere or shows
    // less or more. B's rows use fewer of them; what they leave (`pool`) goes, in this order, to the messages (one row each, as many as stood before:
    // they always have those rows), the SESSION rule over MODEL's own row (where the head had taken MODEL's row: it parts the two groups), the
    // BACKLOG items the backend chose (the first ones; short of rows the last go), then the rule over the equipment (`RESOURCES`, or `USAGE` where
    // the equipment is folded: a rule gives way before what is read, as the rule above the last row always did). What is left stands empty above
    // MESSAGES, where the panel's free rows stand (no other part takes it: a message that had folded stays folded, as the route box and the
    // question come first).
    if(boardWaits&&need()<budget)kept.BOARD=true;
    // 12-09: then its items, one a row left over, up to five (the parts above and below it stand where they stood).
    if(kept.BOARD)while(need()<budget&&take.BOARD<boardItems.length)take.BOARD++;
    let bottomRule=false,sessionRule=false,messagesShown=0,backlogShown=0,topSpare=0,messageHeld=0;
    if(side){
      const heldGit=keepGit&&keepHeld?heldGitRows:0;
      const heldItems=keepLists?lists.reduce((n,e)=>n+Math.min(take[e.name+'_ITEMS'],e.items.length),0):0;
      const before=kept.MESSAGES?Math.min(take.MESSAGES,messageTotal):0;
      messageHeld=messageRows(before).length;
      messagesShown=before;
      // (12-01: with tabs the messages' held rows stay theirs, so the rules the pool draws stand alike in every tab.)
      let pool=heldGit+heldItems+(view.tabs?0:messageHeld-before);
      sessionRule=!keepMetaGap&&sessionAt>=0&&pool>0;pool-=sessionRule?1:0;
      const backlog=lists.find(e=>e.name==='BACKLOG');
      backlogShown=keepLists&&backlog?Math.min(backlog.chosen.length,pool):0;pool-=backlogShown;
      bottomRule=(resourceCount()>0||usageOn&&keepUsageHead&&usageLines().length>0)&&pool>0;pool-=bottomRule?1:0;
      // (the rows the top had before B and does not draw: the section checks below count them, so they decide as they did)
      topSpare=heldGit+heldItems-backlogShown-(sessionRule?1:0);
    }
    const order=[];
    top.forEach((row,i)=>{
      if(heldRows.has(i)||i===tabGapAt&&!keepTabGap)return;
      if(!keepLists&&listRows.has(i))return;
      if(!keepLists&&i===repoAt&&repoButtons){order.push({parts:repoButtons.parts,groups:topGroups.get(i),action:repoButtons.actions});return;}
      if(!keepMetaGap&&sessionAt>=0&&i===sessionAt+1&&sessionRule)order.push({parts:ruleParts(inner)});
      const at=listItemAt.get(i);
      if(at&&at.j>=take[at.entry.name+'_ITEMS'])return;
      if((keepSpacers||!spacers.has(i))&&(keepMetaGap||!metaGaps.has(i))&&(keepOptional||!optional.has(i))&&(keepGit||!gitRows.has(i))&&(keepExtra||!extra.has(i))){
        const head=listHeads.get(i);
        order.push({parts:head?listHeadOf(head):!keepExtra&&oneRow.has(i)?oneRow.get(i):row,groups:topGroups.get(i),action:topActions.get(i)});
        if(head&&head.name==='BACKLOG'){const shown=head.chosen.slice(0,backlogShown),days=Math.max(5,...shown.map(x=>dayOf(x).length));
          for(const item of shown)order.push({parts:backlogLine(item,days),action:'popup:BACKLOG'+(typeof item.key==='string'&&item.key?':'+item.key:'')});}
      }});
    for(const item of order)add(item.parts,item.action,item.groups);
    const headRowsAt=content.length;
    // Each section stands whole (its head and the rows it kept), one after another from the top; the
    // rows left over stand between the sections above and MESSAGES·MEM (spec rule 14: those two keep to
    // the panel's bottom, right above the last row), or under the last section when there are none.
    const lower=[];
    for(const s of SECTIONS){
      if(!kept[s.name])continue;
      if(grouped&&s.name==='ROUTE')continue;     // (under the headings, `GOALS`)
      if(s.goals){
        const {out,area}=goalBlock();
        const most=Math.max(0,budget-1-content.length-topSpare-footRule());
        if(out.length>most&&most>1&&stillRows.length)out.splice(most-1,out.length-most);      // (the still goals' one row stays)
        out.length=Math.min(out.length,most);
        const first=out.findIndex(row=>row.route),end=out.findLastIndex(row=>row.route);
        if(first>=0)routeArea={top:content.length+1+first,bottom:content.length+1+end,...area};
        for(const row of out)add(row.parts,row.action,row.groups);
        continue;
      }
      // QUESTIONS never gives its place to the structural rows above it: those go first (`lastRow`).
      if(s.name!=='QUESTIONS'&&content.length+topSpare+lower.length+sectionSize(s)+(['MESSAGES','MEM','STATUS','BACKLOG'].includes(s.name)?footRule():0)>budget-1)break;
      if(s.disc){for(const item of discBlock(grouped?-1:null))add(item.parts,item.action,item.groups);continue;}
      if(s.shell||s.name==='SCHEDULED'){for(const item of (s.name==='SCHEDULED'?scheduledBlock():shellBlock()))add(item.parts,item.action,item.groups);continue;}
      if(s.box){
        // The rows the route box takes, for the host's wheel (panel rows, as hits count them).
        const {block,area}=routeBlockOf();
        routeArea={top:content.length+1,bottom:content.length+block.length,...area};
        for(const item of block)add(item.parts,item.action,item.groups);
        continue;
      }
      if(s.name==='QUESTIONS'&&boxedQuestions()){
        const key={key:here?'lvl_y':'dim',role:here?'accent-line':'messages',blink:here&&waitBlinks};
        const label=[...(questionCount?[{...text(questionCount,'g_blocked'),role:'accent'},text(' ')]:[]),{...text(summary?.label||'QUESTIONS','dim'),role:'title'}];
        add(boxTop(label,key,{action:'question',arrow:true}).parts,'question',s.groups);
        for(const row of questionRowsIn()){
          if(row.answerTarget)answerTarget=row.answerTarget;
          add(boxRow({parts:row},key).parts,row.action||'question');
        }
        const hidden=hiddenWaits();
        add(boxBottom(key,hidden?hiddenNote('↓',hidden):[],undefined,hidden?hiddenShort('↓',hidden):[]).parts,'question');
        continue;
      }
      // 11-26 (panel B; the person picked "메시지는 본문과 시각을 한 줄에"): beside the native area a message is one row, `← [d2] Review is ready   09:01`
      // (12-02: up to two, `messageRowsOf`).
      if(side&&s.name==='MESSAGES'){
        lower.push({parts:messagesHead(messagesShown),action:s.action,groups:s.groups});
        for(const row of messageRows(messagesShown))lower.push({parts:row,action:s.action});
        continue;
      }
      // (12-01: the records tab's sections stand together under QUESTIONS, MEM with them; elsewhere MESSAGES and MEM keep to the bottom.)
      const into=['MESSAGES','MEM'].includes(s.name)&&!view.records?(parts,action,groups)=>lower.push({parts,action,groups}):add;
      into(s.head(),s.action,s.groups);
      sectionRows(s).forEach((row,i)=>{
        if(row.answerTarget)answerTarget=row.answerTarget;
        into(row,row.action||(s.rowAction?s.rowAction(i):s.action));
      });
    }
    // 11-16: the USAGE rows stand last in the lower block (the last harness's row, where it fits, on the last row below).
    // 11-26 (panel B; the person: "RESOURCES이나 USAGE에 구분선도 없어" / "패널네서 RESOURCES랑 USAGES 글자는 원래 위치로 두지?"): one still rule without
    // a word right above RESOURCES (above USAGE where the equipment is folded); the names stand where and as they stood.
    const bottomRuleRow=()=>({parts:[{...text('─'.repeat(inner),'dim'),role:'messages'}]});
    let resourceEnd=0;
    if(resourceCount()){if(bottomRule)lower.push(bottomRuleRow());lower.push({parts:resourceHead(),...(resourceFoldable?{action:'resources'}:{})});for(const line of resourceLines())lower.push({parts:line});resourceEnd=lower.length;}
    let lastUsage=[];
    if(usageOn&&usageLines().length){
      const list=usageLines(),own=u=>u.harness===harness?['quota']:[];
      if(bottomRule&&!resourceCount())lower.push(bottomRuleRow());
      if(keepUsageHead)lower.push({parts:sectionHead([],'USAGE',[],[[]],false)});
      list.slice(0,-1).forEach(u=>lower.push({parts:usageRowOf(u,inner),groups:own(u)}));
      const end=list.at(-1);
      if(usageShared(end))lastUsage=usageRowOf(end,quotaRoom);else lower.push({parts:usageRowOf(end,inner),groups:own(end)});
    }
    const ruled=!usageOn&&lower.length&&footBase()?1:0;
    // 12-08: the rows a folded host's groups went onto (`resourceMore`) stand only on rows the panel leaves empty, and only as many as every tab
    // leaves (the other tabs are asked, as for the frame's rows above), so no other row moves and RESOURCES stands alike in every tab.
    const empty=height-2-1-content.length-lower.length-ruled;
    if(fromTab?.room)return Math.max(0,empty);
    // (Only with every host row standing: short of rows they go before any host row does.)
    const more=resourceEnd&&resourceFolded&&resHosts===resourceData.length?resourceMore():0;
    let room=Math.min(more,empty);
    if(room>0&&view.tabs&&!fromTab){
      let key=null;try{key=JSON.stringify([{...arguments[0],frame:0},summary,typeof sent==='function'?sent():0,new Date().getFullYear(),gives]);}catch{}
      if(key===null||roomed.key!==key||roomed.measure!==cellWidth)
        roomed={key,measure:cellWidth,room:Math.min(...TABS.filter(t=>t!==view.tab).map(t=>{const left=render({...arguments[0],tab:t,height},{room:true,gives,gap:keepTabGap});return Number.isInteger(left)?left:0;}))};
      room=Math.min(room,roomed.room);
    }
    if(room>0){const was=resourceLines().length;resGpus=room;lower.splice(resourceEnd-was,was,...resourceLines().map(parts=>({parts})));}
    if(fill&&lower.length)while(content.length+lower.length+ruled<height-2-1)add([]);
    for(const row of lower)add(row.parts,row.action,row.groups);
    if(ruled)add([{...text('─'.repeat(inner),'dim'),role:'messages'}]);
    // A reset time that does not fit goes whole, never as a cut `(↻ …`. Spec rule 49 (b): 5h/7d
    // share the last row with the fold button and the gear, which stay however short rows run.
    // Correction 7 (11-13): the model windows (Fable's) stand after 7d; short of cells the row
    // gives way in this order: the reset times, then 5h (the windows shorter than 7d), then the
    // model values from the last, then 7d. Each value goes whole.
    const quotaRow=usageOn?lastUsage:(()=>{
      const groups=[];let cur=[],sep=null;
      for(const part of quota){if(String(part.text)===' │ '){sep=sep||part;if(cur.length)groups.push(cur);cur=[];}else cur.push(part);}
      if(cur.length)groups.push(cur);
      const kind=g=>{const label=g.map(part=>String(part.text)).join('').trim().split(/\s+/)[0];return label==='7d'?'week':/^\d+[mhd]$/.test(label)?'window':'model';};
      const join=gs=>gs.flatMap((g,i)=>i&&sep?[sep,...g]:g);
      let kept=groups.map(g=>g.filter(part=>!/^\(↻/.test(String(part.text))));
      const tries=[groups,kept];
      kept=kept.filter(g=>kind(g)!=='window');tries.push(kept);
      while(kept.some(g=>kind(g)==='model')){const at=kept.map(kind).lastIndexOf('model');kept=kept.filter((_,i)=>i!==at);tries.push(kept);}
      tries.push([]);
      return join(tries.find(gs=>size(join(gs))<=quotaRoom)||[]);
    })();
    const lastEnd=usageOn?usageLines().at(-1):null;
    lastRow(keepQuota?quotaRow:[],usageOn?(lastEnd&&lastUsage.length&&lastEnd.harness===harness?['quota']:[]):keepQuota&&quota.length?['quota']:[],headRowsAt,kept.QUESTIONS?0:1);
  }
  const count=fill?height:Math.min(height,content.length+2),rows=[];
  // Spec rules 16-17, 29 (a): the top border carries Fleet's session-row head on the
  // left: the state glyph, the session number (`[e9]`), the harness name in its Fleet
  // hue and, for a steward, Fleet's `⚑` (spec rule 49 (a): no gear there). The state
  // has no word: glyph, number and frame share its color.
  // An unknown state has no glyph; an unknown number is left out.
  const own=LIVE[state];
  // Spec rule 25: the outer frame takes the color of that state: running and waiting
  // their Fleet session key, idle its harness's color one step back (`rest`), an unknown
  // state or harness the neutral frame gray (the terminal's dim on an unknown face). Route
  // failures and results stay on their own rows' marks; the question box keeps its rose.
  const color=own&&own[1]!=='g_work_off'?own[1]:'dim';
  // Under `rule` the running frame's line stands lit and still (BORDER_LIT of the face's ramp).
  const frameText=v=>ruleMoving&&/^[─│┌┐└┘]+$/.test(v)?{...text(v,'g_spin'),role:'orbit',tone:'arc',level:BORDER_LIT}:
    {...text(v,color),role:color==='dim'?'frame':'frame-state',...(own&&color==='dim'&&harnessName?{rest:harnessName}:{})};
  // Spec rule 29, 35 (a): a steward's `⚑` alone blinks in Fleet's steward pink
  // (`tag_steward` ↔ `tag_steward_dim`) on the panel's one beat, idle or not; without
  // color, bold ↔ plain. Its number keeps the steward color without blinking, as on
  // Fleet's session row (`tag_steward`); without color, plain weight.
  const cellsOf=parts=>parts.reduce((n,p)=>n+measure(clean(p.text)),0);
  const steward=model.steward===true;
  const plain=model.no_color===true||cfg.theme==='mono';
  const stewardPart=v=>({...text(v,beat?'tag_steward':'tag_steward_dim'),beat:true,role:'steward',...(plain?{bold:beat,dim:false}:{})});
  const stewardTag=v=>({...text(v,'tag_steward'),role:'steward',...(plain?{bold:false,dim:false}:{})});
  const tag=/^\[[^\]?]{1,16}\]$/.test(String(model.tag||''))?String(model.tag).slice(1,-1):'';
  const harnessName=['claude','codex','opencode'].includes(harness)?harness:'';
  const glyphPart=own?[{...text(own[0]==='spin'?spinGlyph.text:own[0],own[0]==='spin'&&harnessName?'hb_'+harnessName:own[1]),...(own[0]==='spin'?{spin:true}:{}),role:'session'}]:[];
  const tagPart=tag?[text('[','dim'),steward?stewardTag(tag):{...text(tag,own?own[1]:'dim'),role:'session'},text(']','dim')]:[];
  const harnessPart=harnessName?[text(harnessName,'hb_'+harnessName)]:[];
  // 12-07 (panel supervision, piece D): the flag stands beside the number as the steward button, a steward's `⚑` (its
  // blink as before) or, not supervising, a dim `⚐`; a press opens the steward popup (`steward`). Short of cells the
  // harness goes first; the number and the flag stay with the glyph.
  // 11-18: the flag is followed by one more cell: `⚑` (U+2691) is drawn two cells wide in some terminals and would
  // touch what follows; the width still counts it as one cell and the second cell is counted as a cell.
  const flagPart=[{...(steward?stewardPart('⚑'):text('⚐','dim')),button:'steward'},text(' ')];
  const headParts=pieces=>{const shown=pieces.filter(x=>x.length);return shown.length?[frameText(' '),...shown.flatMap((x,i)=>i?[text(' '),...x]:x),frameText(' ')]:[];};
  // Spec rule 49 (a): right of the head the top border is the line alone; the gear stands
  // inside, at the right end of the last row.
  const room=Math.max(0,width-3);
  const leftParts=
    [[glyphPart,tagPart,flagPart,harnessPart],[glyphPart,tagPart,flagPart],[tagPart,flagPart],[flagPart]].map(headParts).find(x=>cellsOf(x)<=room)||[];
  const label=clip(leftParts,room);
  {let at=1;for(const p of label.parts){if(p.button==='steward'){hits.push({row:0,left:at,right:at+1,action:'steward'});break;}at+=cellsOf([p]);}}
  const foot=clip(edge.length?[text(' '),...edge,text(' ')]:[],width-4);
  // Spec rule 47: the frame's line cells, each at its place round the frame, clockwise from the
  // top-left corner. The head's words on the top border and the foot's on the bottom one are no
  // line: the scanners pass behind them (they keep their own colors).
  const W=width,H=count,around=2*W+2*(H-2),arc=Math.max(1,Math.round(around*BORDER_ARC)),start=label.used+1;
  const waveShades=waveSteps(around,borderColors>256?WAVE_STEPS:FACES.dark.orbit.length-1);
  const place=(y,x)=>y===0?x:x===W-1&&y<H-1?W-1+y:y===H-1?2*W+H-3-x:2*W+2*H-4-y;
  // A moving frame cell at a frame: on the arc, its shade (0 the head), past its tail the neutral frame
  // gray; on the wave, its level; waiting, the breath's red.
  function borderCell(at,ch,tick){
    const local=borderTick(tick);
    if(moving==='border'){
      const k=orbitShade(mod(orbitHead(local,around,start)-at,around),arc);
      return k<0?{...text(ch,'dim'),role:'frame'}:{...text(ch,'g_spin'),role:'orbit',tone:'arc',level:k};
    }
    if(moving==='scanners')return {...text(ch,'g_spin'),role:'orbit',tone:'wave',level:waveLevel(at,local,around,waveShades)};
    return {...text(ch,'g_blocked'),role:'orbit',tone:'breath',step:breathStep(local,breathSteps),steps:breathSteps};
  }
  const border=(y,x,ch)=>moving?borderCell(place(y,x),ch,frame):frameText(ch);
  const borderRun=(y,from,to)=>Array.from({length:Math.max(0,to-from+1)},(_,i)=>borderCell(place(y,from+i),'─',frame));
  // Neighbouring cells of one look stand as one part.
  const joined=parts=>parts.reduce((out,part)=>{const last=out.at(-1),{text:a,...x}=part;
    if(last){const {text:b,...y}=last;if(JSON.stringify(x)===JSON.stringify(y)){out[out.length-1]={...last,text:b+a};return out;}}
    out.push(part);return out;},[]);
  rows.push(moving?joined([border(0,0,'┌'),...label.parts,...borderRun(0,label.used+1,W-2),border(0,W-1,'┐')]):
    [frameText('┌'),...label.parts,frameText('─'.repeat(Math.max(0,width-2-label.used))),frameText('┐')]);
  const frameRow=(parts,y)=>{const fitted=clip(parts,inner);return [border(y,0,'│'),text(' '),...fitted.parts,text(' '.repeat(Math.max(0,inner-fitted.used)+1)),border(y,W-1,'│')];};
  for(let i=0;i<count-2;i++)rows.push(frameRow(content[i]||[],i+1));
  rows.push(moving?joined([border(H-1,0,'└'),border(H-1,1,'─'),...foot.parts,...borderRun(H-1,2+foot.used,W-2),border(H-1,W-1,'┘')]):
    [frameText('└─'),...foot.parts,frameText('─'.repeat(Math.max(0,width-3-foot.used))+'┘')]);
  const painted=appearance(rows,cfg,{colors:borderColors,noColor:model.no_color===true,background,harness,ground});
  // The rows whose spinner cells turn between paints (the host swaps only those cells).
  const spins=rows.map((row,i)=>row.some(part=>part.spin)?i:-1).filter(i=>i>=0&&i<count);
  // Only a blinking part needs the one-second repaint (a spinner and the frame turn on their own).
  const blinks=rows.slice(0,count).some(row=>row.some(part=>part.beat));
  // Spec rule 47 (d): the moving frame's line cells (row, column and glyph, in their order round
  // the frame), those cells painted at any spinner frame, and the next frame they change at (the
  // scanners: the next frame they move on, every frame on a frame of 60 cells or more; a breath:
  // its next step). The host writes their changed cells only, on the beat it already keeps.
  const cells=[];
  if(moving){
    for(let x=0;x<W;x++)if(x===0||x>label.used&&x<W-1||x===W-1)cells.push({row:0,col:x,ch:x===0?'┌':x===W-1?'┐':'─'});
    for(let y=1;y<H-1;y++)cells.push({row:y,col:W-1,ch:'│'});
    for(let x=W-1;x>=0;x--)if(x<=1||x>1+foot.used&&x<W-1||x===W-1)cells.push({row:H-1,col:x,ch:x===0?'└':x===W-1?'┘':'─'});
    for(let y=H-2;y>0;y--)cells.push({row:y,col:0,ch:'│'});
  }else if(ruleMoving){
    // `rule`: the head rule's cells (where the rule stands; a panel short of rows that drops it moves nothing).
    // 11-22: the SESSION head's rule alone: its cells, from its first to its last, wherever the head's name and value leave them.
    const y=rows.findIndex((r,i)=>i>0&&i<count-1&&r.some(part=>part.rule));
    if(y>0){let col=0,k=0;const row=[];
      for(const part of rows[y]){const w=cellsOf([part]);if(part.rule)for(let x=0;x<w;x++)row.push({row:y,col:col+x,ch:'─',rule:k++});col+=w;}
      ruleLen=Math.max(1,row.length);cells.push(...row);}
  }
  // 11-15: the waiting blink's cells (the QUESTIONS rows' red letters) ride the same motion, on Fleet's beat (11-16).
  const framed=cells.length;
  if(waitBlinks)cells.push(...blinkCells(rows,measure,clean,1,count-1));
  const blinked=cells.length>framed;
  const motion=cells.length?{cells,
    at:tick=>appearance([cells.map(c=>c.blink?{...c.blink,text:c.ch,blinkTone:blinkTone(tick)}:c.rule!==undefined?ruleLook(c.rule,tick,ruleLen):borderCell(place(c.row,c.col),c.ch,tick))],cfg,{colors:borderColors,noColor:model.no_color===true,background,harness,ground})[0],
    next:tick=>Math.min(blinked?blinkNext(tick):Infinity,framed?frameNext(tick):Infinity)}:null;
  function frameNext(tick){const local=borderTick(tick),shift=Math.trunc(tick)-local;
      if(ruleMoving){const r=ruleTick(tick);return Math.trunc(tick)+scanNext(r,ruleLen)-r;}
      if(moving==='scanners')return Math.trunc(tick)+1;
      if(moving==='border'){const k=Math.floor(local*around/BORDER_LAP);let n=Math.ceil((k+1)*BORDER_LAP/around);if(n<=local)n=local+1;return n+shift;}
      const now=breathStep(local,breathSteps);for(let t=local+1;t<=local+BORDER_BREATHE;t++)if(breathStep(t,breathSteps)!==now)return t+shift;return local+BORDER_BREATHE+shift;}
  const animated=!!motion||rows.slice(0,count).some(row=>row.some(part=>part.spin||part.beat));
  // The statusline groups this paint actually shows (cut rows count; dropped ones do not).
  const groups=[...new Set(contentGroups.slice(0,Math.max(0,count-2)).flat())];
  if(routeArea&&routeArea.bottom>count-2)routeArea=null;
  if(answerTarget&&!hits.some(h=>h.action==='question:'+answerTarget))answerTarget='';
  return {rows:painted,hits:hits.filter(h=>h.row<count),color,routeArea,answerTarget,groups,animated,blinks,spins,motion};
}
// 11-15 (small fixes): key words packed into rows of `inner` cells, broken only between their pieces
// (` · ` stands between them); a piece wider than a row breaks at its spaces, a word wider than a
// row ends in `…`. Short of `rows`, the pieces before the last go first, from the end backward, so
// the closing key (the last piece) stays. Every popup's key line is this one rule.
function keyRows(pieces,inner,{rows=Infinity,cellWidth,keep=null}={}){
  const measure=cellWidth||(s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0));
  const room=Math.max(1,inner);
  const word=w=>{if(measure(w)<=room)return w;let t='',u=0;for(const c of w){const n=measure(c);if(u+n>room-1)break;t+=c;u+=n;}return t+'…';};
  const wrap=piece=>{const out=[];let row='';for(const w of String(piece).split(' ').filter(Boolean).map(word)){const next=row?row+' '+w:w;if(row&&measure(next)>room){out.push(row);row=w;}else row=next;}if(row)out.push(row);return out;};
  const pack=list=>{
    const out=[];let row='';
    for(const piece of list){
      if(measure(piece)>room){if(row)out.push(row);const lines=wrap(piece);out.push(...lines.slice(0,-1));row=lines.at(-1)||'';continue;}
      const next=row?row+' · '+piece:piece;
      if(row&&measure(next)>room){out.push(row);row=piece;}else row=next;
    }
    if(row)out.push(row);
    return out;
  }
  const list=pieces.map(x=>String(x).trim()).filter(Boolean);
  let out=pack(list);
  // (12-10: a piece `keep` names goes after every other, the memo board's `a` `c` `x`)
  while(out.length>rows&&list.length>1){let at=list.length-2;while(keep&&at>=0&&keep(list[at]))at--;list.splice(at>=0?at:list.length-2,1);out=pack(list);}
  return rows>0?out.slice(-rows):[];
}
// 11-15 (popup design, 공통): one frame for every popup (the questions now; the routes, LAB and
// sessions use it as it is). It stands in the middle of the window, the native area and the panel
// together; with the folded strip under the native area, in the middle of the rows above it (the
// strip is never covered). A thin grey rounded line, one empty cell away from what it covers (a
// native that paints its own background, or a wide character on the edge, ends there). The top
// line carries the title and `✕`, the bottom line the sections (the current one bright), and the
// row above it the keys (the content's last row). Width: text wraps at 76 cells; narrower than 80
// cells the window less 4; narrower than 28 the whole window. A table popup stands up to 116 cells, the routes popup up to 196, the question popup up to 132. Height: the content's, at most the
// rows above the strip less 2 (the content then pages inside). Display only: the keys go to the
// popup's owner (the host) while it stands; nothing here reads input.
// 11-18: the routes popup alone stands up to 196 cells (`route`: 148, then "더 늘려"; the read for it takes `columns` up to 200), the question
// popup up to 132 (`question`: "가로 길이를 좀 늘려줘라. 가독성이 안좋다"; 104 was too little for the person), the other table popups at most 116.
// `text` (76) is no popup's now; a popup asked for with no kind keeps it.
const POPUP_TEXT=76,POPUP_TABLE=116,POPUP_ROUTE=196,POPUP_QUESTION=132;
// A foreground's gray level (0 black .. 255 white), or null for a hue or the terminal's own color.
function grayLevel(fg){
  if(Number.isInteger(fg)){
    if(fg>=232&&fg<=255)return 8+10*(fg-232);
    if(fg>=16&&fg<=231){const n=fg-16,r=Math.floor(n/36),g=Math.floor(n/6)%6,b=n%6;return r===g&&g===b?(r?55+40*r:0):null;}
    return ({0:0,7:192,8:128,15:255})[fg]??null;
  }
  const m=/^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(String(fg??''));
  if(!m)return null;
  const [r,g,b]=m.slice(1).map(x=>parseInt(x,16));
  return Math.max(r,g,b)-Math.min(r,g,b)<=8?Math.round((r+g+b)/3):null;
}
// 11-15: a popup's own look where the panel shows hue (the face's `popup`, `popupLine`, `popupTitle`, `bright` and
// `popupFloor`; an unknown face the dark one's, as the veil): every cell of its frame on the ground (no
// part keeps a ground or a reversed cell of its own: inside a popup there are two grounds, the popup's
// and the chosen choice's), the line and the title bright, a word in the terminal's own color the
// brightest, a dim or gray word no fainter than the floor. A hue (a state, a harness, the question's
// rose) keeps its color and reads at its full strength (a dim one is no longer dimmed).
// 11-17: the popup's ground, line, title and chosen ground are the face's 256-color step, or in 24-bit color
// (where the terminal says it takes it) its `rgb` value.
const popupTone=(F,key,colors)=>colors>256&&F.rgb&&F.rgb[key]!==undefined?F.rgb[key]:F[key];
// 12-16: where the color of this window's ground is known (`ground`, the one a native painted itself) and it is of
// this face's lightness, the popup's `popup`, `popupLine` and `chosen` are taken from it toward the face's colors
// (`popupOn`); else the face's fixed values. (A light theme setting over a dark
// painted ground, or the reverse, keeps the face's own: its words would not read on a color taken from that ground.)
function popupFace(F,light,ground){
  const rgb=groundRgb(ground);
  if(!rgb||!F.popupOn||(0.299*rgb[0]+0.587*rgb[1]+0.114*rgb[2]>=128)!==light)return F;
  const out={...F,rgb:{...F.rgb}};
  for(const [key,[toward,share]] of Object.entries(F.popupOn)){
    const hex=mix(rgb,groundRgb(toward),share);out[key]=to256(groundRgb(hex));out.rgb[key]=hex;}
  return out;
}
function popupLook(part,F,light,colors=256){
  const floor=grayLevel(F.popupFloor),level=grayLevel(part.foreground),faint=v=>light?v>floor:v<floor;
  const ground={background:popupTone(F,'popup',colors),reverse:false};
  if(part.popupLine)return {...part,foreground:popupTone(F,'popupLine',colors),dim:false,...ground};
  const own=part.foreground===null||part.foreground===undefined||part.foreground===-1;
  if(!own&&level===null)return {...part,dim:part.role==='question-markdown'&&part.dim===true,...ground};
  if(part.popupTitle)return {...part,foreground:popupTone(F,'popupTitle',colors),dim:false,...ground};
  if(own)return {...part,foreground:part.dim?F.popupFloor:F.bright,dim:false,...ground};
  return part.dim||faint(level)?{...part,foreground:F.popupFloor,dim:false,...ground}:{...part,...ground};
}
function popupWidth(cols,kind='text'){
  if(cols<28)return Math.max(4,cols);
  if(cols<80)return cols-4;
  return kind==='route'?Math.min(POPUP_ROUTE,cols-4):kind==='question'?Math.min(POPUP_QUESTION,cols-4):kind==='table'?Math.min(POPUP_TABLE,cols-4):POPUP_TEXT;
}
// The rows the content may take inside the frame. A low window gives up the empty rows round the
// frame first (under 8 rows), then its bottom line (3 rows or fewer), so the content keeps rows.
function popupHeight(space){return space>=8?space-2:space;}
function popupRoom(rows,band=0){const H=popupHeight(Math.max(1,rows-band));return Math.max(0,H>3?H-2:H-1);}
function popup({cols,rows,band=0,kind='text',title=[],body=[],sections=[],current=0,model={},configuration,cellWidth,background='',ground='',fixedTop=false}){
  const measure=cellWidth||(s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0));
  const styles=model.styles||{},text=(value,key='dim')=>({text:String(value??''),...(styles[key]||{dim:key==='dim'})});
  const clean=s=>String(s??'').replace(/[\x00-\x1f\x7f-\x9f]/g,' ');
  const size=parts=>parts.reduce((n,p)=>n+measure(clean(p.text)),0);
  // (11-15: a part that carries its cells as Fleet measured them, `cells`, takes them whole: the row is laid
  // out by the measure Fleet drew it with.)
  function clip(parts,limit){let out=[],used=0;for(const part of parts){
    if(Number.isInteger(part.cells)&&used+part.cells<=limit){const {cells,...rest}=part;out.push({...rest,text:clean(part.text)});used+=cells;continue;}
    let t='';for(const c of clean(part.text)){const w=measure(c);if(used+w>limit)break;t+=c;used+=w;}if(t){const {cells,...rest}=part;out.push({...rest,text:t});}if(used>=limit)break;}return {parts:out,used};}
  const cut=(parts,limit)=>size(parts)<=limit?parts:limit<1?[]:[...clip(parts,limit-1).parts,{...text('…','dim')}];
  const space=Math.max(1,rows-band),W=Math.min(cols,popupWidth(cols,kind)),inner=Math.max(0,W-4);
  const maxH=popupHeight(space),shut=maxH>3,list=body.slice(0,Math.max(0,shut?maxH-2:maxH-1)),H=Math.min(maxH,list.length+(shut?2:1));
  const x=Math.floor((cols-W)/2),y=Math.max(0,Math.round((space-(fixedTop?maxH:H))/2));
  // 11-15 (panel polish 3): where nothing behind it is veiled (mono, eight colors, NO_COLOR) the
  // frame's line is bright instead of the messages' gray.
  const bright=veil(configuration,{colors:model.colors??256,noColor:model.no_color===true,background})===null;
  const line=v=>bright?{text:v}:{text:v,popupLine:true};
  // The top line: `╭─ title ──… ✕ ─╮`; a title too long ends in `…`, the `✕` stays.
  const room=Math.max(0,W-10),name=room>=4?cut(title.map(p=>({...p,text:clean(p.text),popupTitle:true})),room):[];
  const head=name.length?[line('╭─ '),...name,line(' ')]:[line('╭─')];
  const close=W>=8?[text(' ','dim'),text('✕','dim'),line(' ─╮')]:[line('╮')];
  const top=[...head,line('─'.repeat(Math.max(0,W-size(head)-size(close)))),...close];
  // The bottom line: the sections, the current one bright.
  // (11-20: a section's name on the line is its own, `STATUS` in English like the rest; its press opens it by its key.)
  const named=i=>String(sections[i]);
  const names=sections.flatMap((s,i)=>[...(i?[text(' · ','dim')]:[]),{...text(named(i),i===current?'loc_repo':'dim'),role:i===current?'':'title',bold:i===current}]);
  const listed=names.length&&size(names)+6<=W?[line('╰─ '),...names,line(' ')]:[line('╰─')];
  const bottom=[...listed,line('─'.repeat(Math.max(0,W-size(listed)-1))),line('╯')];
  const frame=[top];
  // 11-15 ("질문 선지 선택 효과를 틴트로"): a row the question editor marks chosen (`tint`) stands on the
  // chosen ground across the popup's inside, its content's cells exactly (the cell each side between
  // it and the side line keeps the popup's ground); mono, eight colors and NO_COLOR reverse those cells.
  for(const row of list){const fit=clip(Array.isArray(row)?row:[],inner),chosen=Array.isArray(row)&&row.some(p=>p&&p.tint===true);
    const cells=[...fit.parts,text(' '.repeat(Math.max(0,inner-fit.used)))].map(p=>chosen?{...p,chosenRow:true}:p);
    frame.push([line('│ '),...cells,line(' │')]);}
  if(shut)frame.push(bottom);
  // One empty cell round the frame where the window has it.
  const left=x>0?1:0,right=x+W<cols?1:0,above=y>0?1:0,below=y+H<space?1:0;
  const blank=n=>({text:' '.repeat(n)});
  const out=[];
  if(above)out.push([blank(W+left+right)]);
  for(const row of frame)out.push([...(left?[blank(1)]:[]),...row,...(right?[blank(1)]:[])]);
  if(below)out.push([blank(W+left+right)]);
  const cfg={...defaults,...configuration,shade:'none'};
  let painted=appearance(out,cfg,{colors:model.colors??256,noColor:model.no_color===true,background}),picked=null;
  // Where the panel shows hue the frame stands on its own ground (`popupLook`), and (11-15: "바운더리와
  // 틴트의 간격이 ... 좌우가 더 좁거든? 스페이스바 한칸 정도 여백을 더") so does the one empty cell each side of it
  // on the frame's rows, where the window has it; the empty rows above and below keep the terminal's
  // own (they part it from what it covers). The chosen row's cells take the chosen ground.
  if(!bright){
    const known=face(cfg.theme,background),light=known==='light',colors=model.colors??256;
    const F=popupFace(FACES[known||'dark'],light,ground);
    // (12-26: the cells the mouse has selected: the popup's ground written on its words' own color, one look over every row; null: the cells reversed.)
    picked={foreground:popupTone(F,'popup',colors),background:F.body,reverse:false,dim:false};
    painted=painted.map((row,i)=>{
      const inFrame=i>=above&&i<above+frame.length;if(!inFrame)return row;
      return row.map((part,k)=>(left&&k===0)||(right&&k===row.length-1)?{...part,background:popupTone(F,'popup',colors),margin:true}:
        part.chosenRow?{...popupLook(part,F,light,colors),background:popupTone(F,'chosen',colors)}:popupLook(part,F,light,colors));
    });
  }else painted=painted.map(row=>row.map(part=>part.chosenRow?{...part,reverse:true}:part));
  painted=painted.map(row=>row.map(({popupLine,popupTitle,chosenRow,tint,...part})=>part));
  // Presses, in window cells: `✕` closes, a section's name opens its popup.
  const hits=[];
  list.forEach((parts,i)=>{
    if(parts.some(p=>p.answerRow))hits.push({row:y+i+1,left:x+2,right:x+W-3,action:'answer-write'});
    const choice=parts.find(p=>Number.isInteger(p.choiceIndex));
    if(choice)hits.push({row:y+i+1,left:x+2,right:x+W-3,action:'answer-choice:'+choice.choiceIndex});
  });
  if(close.length>1)hits.push({row:y,left:x+W-4,right:x+W-3,action:'popup-close'});
  let at=x+3;for(let i=0;i<sections.length&&shut&&listed.length>2;i++){const n=measure(clean(named(i)));hits.push({row:y+H-1,left:at,right:at+n-1,action:'popup:'+sections[i]});at+=n+3;}
  return {rows:painted,left:x-left,top:y-above,width:W+left+right,height:out.length,frame:{left:x,top:y,width:W,height:H},inner,body:list.length,hits,picked};
}
// 11-15 (panel polish 3): while a popup stands, the one gray everything behind it reads in (the
// native's rows, the panel, the strip; no other color, no background): its face's `veil` (an
// unknown face the dark one's). Null where the panel shows no hue (mono, eight colors, NO_COLOR):
// nothing is veiled there and the popup's frame is bright instead.
function veil(configuration={},{colors=256,noColor=false,background='',ground=''}={}){
  const theme={...defaults,...configuration}.theme;
  if(noColor||!(colors>=256)||theme==='mono')return null;
  if(ground){const gt=groundTone(ground,'veil',colors);if(gt!==undefined)return gt;}
  return FACES[face(theme,background)||'dark'].veil;
}
// 11-16 (the person: "블록 안에서 구분선을 하나 긋고, 양식을 맞추자. [6c] claude opus 5.5 xhigh 이런식으로"): one peer request's
// rows, drawn here alone for the route box (beside the native area and under it) and the MESSAGES popup. Its head reads
// as a route's doer row: the mark (→ sent, ← received, ✓/✕ closed), the other session's Fleet number, then its harness
// in the color a route's doer takes (the backend's `paint`; 12-01, the person: "request 형식에 모델명은 제외하게끔 하자. 모델은
// 바뀔수가 있으니까. 하네스까지만 쓰면 될것 같네..": the model and effort are no longer drawn, the harness alone names the session),
// and the age at the right edge, where a route keeps its time. Two cells in, the title where a route's title stands with the status after it,
// dim (11-30: on the title's own row, no row of its own), as `titled`; `one` is the one-row form. Short of
// cells the age goes first, then the title is cut with `…` (past that the harness goes, then the title); the other session
// and the status stay.
function requestForms(q,{text,measure,width,arrow='loc_repo'}){
  const clean=s=>String(s??'').replace(/[\x00-\x1f\x7f-\x9f]/g,' ');
  const size=parts=>parts.reduce((n,p)=>n+measure(clean(p.text)),0);
  const clip=(parts,limit)=>{const out=[];let used=0;for(const part of parts){let s='';for(const c of clean(part.text)){const w=measure(c);if(used+w>limit)break;s+=c;used+=w;}if(s)out.push({...part,text:s});if(used>=limit)break;}return out;};
  const cut=(parts,limit)=>size(parts)<=limit?parts:limit<1?[]:[...clip(parts,limit-1),text('…','dim')];
  const pad=n=>text(' '.repeat(Math.max(0,n)));
  const paint=q.paint&&typeof q.paint==='object'?q.paint:{};
  const piece=p=>p&&typeof p==='object'&&clean(p.text).trim()?[{...p,text:clean(p.text)}]:[];
  // 11-27 (the person, the eight marks: "여덟 가지 모두 지음"): a closed request keeps which way it went after its result
  // (`✓ ←`, `✕ →`), the result in green or red and the direction in the request color, a cell between them. A record
  // without `way` takes it from `side`; with neither the result stands alone.
  const way=q.way==='→'||q.way==='←'?q.way:q.side==='out'?'→':q.side==='in'?'←':'';
  const closed=q.glyph==='✕'||q.glyph==='✓';
  const mark=closed?[text(q.glyph,q.glyph==='✕'?'lvl_r':'lvl_g'),...(way?[text(' '),text(way,arrow)]:[])]:[text(String(q.glyph||way||'→'),arrow)];
  // 11-18 (the person: "세션 id 외에도 repo 위치까지 request는 표시를 해주는게 좋겠네"): the other session's repository name, dim, after its number
  // (`[c2] other-repo`); the backend sends none for a session of this window's own repository or one whose it does not know. It is part
  // of who the request is with, so it stays after the harness and age have gone, and the title goes before it does.
  const repo=clean(q.repo||'').trim()?[text(clean(q.repo).trim(),'dim')]:[];
  const who=q.who?[text(String(q.who),'dim'),...(repo.length?[text(' '),...repo]:[])]:[];
  const H=piece(paint.harness);
  const title=[text(String(q.title||q.id),'loc_repo')];
  // (11-30, the person: "끝난 요청은 ✓만 남긴다": a finished request's `final answer` is not written; its `✓` says it. Other states keep their word.)
  const status=q.status&&q.kind!=='request-done'?[text(String(q.status),q.kind==='request-rejected'?'lvl_r':'dim')]:[];
  const age=q.age?[text(String(q.age),'dim')]:[];
  const joint=[text(' · ','dim')],indent=[text('  ')];
  const spaced=list=>list.filter(x=>x.length).flatMap((x,i)=>i?[text(' '),...x]:x);
  // A row with the age at the right edge, one cell at least between them; null where it does not fit.
  const ended=(left,end)=>size(left)+1+size(end)<=width?[...left,pad(width-size(left)-size(end)),...end]:null;
  const drops=[[H,age],[H,[]]];
  const lead=w=>[...mark,...(w.length?[text(' '),...w]:[])];
  let head=null;
  for(const [h,e] of [...drops,[[],[]]]){
    const left=lead(spaced([who,h])),row=e.length?ended(left,e):size(left)<=width?left:null;
    if(row){head=row;break;}
  }
  head=head||cut(lead(who),width);
  // 11-30 (review of #2028, twice): the second row says which request it is before it says why. An unread delivery's status is its word and
  // the reason the other window holds it (`awaiting delivery · text stands in its input · …`). Where the whole title and the whole status
  // (or the short word) fit the row, they stand there. Else the backend's short `status_head` (`awaiting delivery`, with or without a reason after it) goes to the
  // head row (`→ [c2] · awaiting delivery`, cut with `…` where even that is short) and the title keeps the whole second row; the reason is
  // read in MESSAGES (the one-row form below keeps it whole).
  const headWord=typeof q.status_head==='string'&&q.status_head.trim()?[text(clean(q.status_head).trim(),'dim')]:[];
  const roomWith=(standing,lead)=>width-size(lead)-size(joint)-size(standing);
  // (Where not even three cells of the title fit beside the status, the status stands alone on the row: it is the part that stays.)
  const place=(standing,lead,least)=>{const room=roomWith(standing,lead);return room>=least?[...lead,...cut(title,room),...joint,...standing]:null;};
  const wholeRow=status.length?place(status,indent,size(title))||(headWord.length?place(headWord,indent,size(title)):null):null;
  const titled=!status.length?[...indent,...cut(title,width-2)]
    :wholeRow||(headWord.length?[...indent,...cut(title,width-2)]:place(status,indent,3)||[...indent,...cut(status,width-2)]);
  if(status.length&&headWord.length&&!wholeRow){
    const word=(()=>{
      for(const [h,e] of [...drops,[[],[]]]){
        const left=[...lead(spaced([who,h])),...joint,...headWord],row=e.length?ended(left,e):size(left)<=width?left:null;
        if(row)return row;
      }
      const room=width-size(lead(who))-size(joint);
      return room>=4?[...lead(who),...joint,...cut(headWord,room)]:null;
    })();
    if(word)head=word;
  }
  // (`→ [c2] other-repo · title`: with no harness between them, the repository and the title read as the sketch does.)
  const body=(w,t,bare=false)=>[...lead(w),...(t.length?[bare&&repo.length?joint[0]:text(' '),...t]:[]),...(status.length?[...joint,...status]:[])];
  const one=(()=>{
    for(const [h,e] of drops){
      const left=body(spaced([who,h]),title,!h.length),row=e.length?ended(left,e):size(left)<=width?left:null;
      if(row)return row;
    }
    for(const h of [H,[]]){const w=spaced([who,h]),left=width-size(body(w,[]))-(!h.length&&repo.length?size(joint):1);if(left>=3)return body(w,cut(title,left),!h.length);}
    if(size(body(who,[]))<=width)return body(who,[]);
    // Too narrow for the repository name beside the number and the status: it goes last of all, and the title with the number stays.
    if(repo.length&&q.who){const tag=[text(String(q.who),'dim')],left=width-size(body(tag,[]))-1;if(left>=0)return left>=3?body(tag,cut(title,left)):body(tag,[]);}
    // 11-17: a status that does not fit even with no title (`awaiting delivery · why`) keeps its first word whole and ends in `…`.
    if(status.length&&typeof q.status_head==='string'&&q.status_head){
      const room=width-size(lead(who))-size(joint);
      if(room>=measure(q.status_head))return [...lead(who),...joint,...cut(status,room)];
    }
    const left=width-size(body([],[]))-1;
    return left>=3?body([],cut(title,left)):cut([...mark,text(' '),...title],width);
  })();
  return {head,titled,one};
}
// A text wrapped at word boundaries into rows of `width` cells, each led by `lead` (a word wider than a row goes on by grapheme); shared by the
// MESSAGES popup and the MEM popup (11-20), which draw their rows by one rule.
function makeWrapText(measure,text,clean){
  return (value,key,width,lead='  ')=>{
    const out=[];const room=Math.max(4,width-measure(lead));
    for(const paragraph of clean(value).split(/\s*\n\s*/)){
      let row='',used=0;
      for(const word of paragraph.split(/(\s+)/).filter(Boolean)){
        const w=measure(word);
        if(/^\s+$/.test(word)){if(used&&used<room){row+=' ';used++;}continue;}
        if(used&&used+w>room){out.push([text(lead),text(row.trimEnd(),key)]);row='';used=0;}
        if(w>room){for(const g of graphemes(word)){const gw=measure(g);if(used+gw>room){out.push([text(lead),text(row,key)]);row='';used=0;}row+=g;used+=gw;}continue;}
        row+=word;used+=w;
      }
      if(row.trim())out.push([text(lead),text(row.trimEnd(),key)]);
    }
    return out;
  };
}
// `value` in two: what fits in `room` cells, broken at a blank past the row's first third, and the rest.
function splitRow(value,room,measure){
  const g=graphemes(value);let used=0,end=0,blank=0;
  for(;end<g.length&&used+measure(g[end])<=room;end++){if(/\s/.test(g[end])&&used*3>=room)blank=end;used+=measure(g[end]);}
  const at=end<g.length&&!/\s/.test(g[end])&&blank?blank:end;
  return [g.slice(0,at).join('').trimEnd(),g.slice(at).join('').trimStart()];
}
// 12-22 (the person: "팝업 보드쪽 가독성을 높이는 작업은 계속 필요하겠어", then the picked sketch): the MEM popup as entries of the list screen
// (`status-list.cjs`): the records by day (`Today 54 ───`), each two rows: its mark, its kind in its group's color, its title (bold) and, of a
// global one, that at the right end; then what a decision chose, else how the title goes on, else its body's start. `open` holds the keys of the opened ones: only their
// bodies are laid out, behind a bar, in their own line breaks, going on from what the head row says (a title it cut stands whole).
// `records` is the backend's list; until it comes, or where it could not be read (`failed`), the panel's own five stand with that said under them.
// Short of cells the global mark goes, then the kind, from every row together, and the opened rows say them. Keys: `i:mem:<id>`.
function memoryEntries({model={},records=null,failed=false,columns=72,cellWidth,open=new Set(),now=new Date()}={}){
  const measure=cellWidth||(s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0));
  const styles=model.styles||{},text=(value,key='dim')=>({text:String(value??''),...(styles[key]||{dim:key==='dim'})});
  const clean=s=>String(s??'').replace(/[\x00-\x1f\x7f-\x9f]/g,' '),label=(name,fallback)=>model.labels?.[name]||fallback;
  const wrapText=makeWrapText(measure,text,clean),size=parts=>parts.reduce((n,p)=>n+measure(p.text),0);
  const clip=(value,limit)=>{if(measure(value)<=limit)return value;let out='',used=0;for(const c of value){const w=measure(c);if(used+w>limit-1)break;out+=c;used+=w;}return limit>0?out.trimEnd()+'…':'';};
  const dayOf=back=>{const d=new Date(now.getFullYear(),now.getMonth(),now.getDate()-back);return [d.getFullYear(),d.getMonth()+1,d.getDate()].map(n=>String(n).padStart(2,'0')).join('-');};
  const today=dayOf(0),yesterday=dayOf(1);
  const dayName=day=>day===today?label('mem_today','Today'):day===yesterday?label('mem_yesterday','Yesterday'):day.startsWith(today.slice(0,5))?day.slice(5):day.slice(2)||'·';
  const list=(records||(Array.isArray(model.memory_items)?model.memory_items:[]).map(m=>({...m,lines:[m?.text]}))).filter(m=>Array.isArray(m?.lines)&&clean(m.lines[0]).trim());
  const waiting=records?null:text(failed?label('popup_unread','could not read'):'⠏ '+label('popup_loading','loading'));
  const LEAD='    │ ',LEAST=14,wide=Math.max(0,...list.map(m=>measure(clean(m.kind)))),kinds=columns-6-wide>=LEAST;
  const everywhere=label('mem_global','all projects'),marked=columns-(kinds?6+wide:4)-2-measure(everywhere)>=LEAST;
  const entries=[],days=[];
  for(const m of list){const day=String(m.day||'');if(days.at(-1)?.day!==day)days.push({day,items:[]});days.at(-1).items.push(m);}
  for(const {day,items} of days){
    // (the panel's five are not a day's count)
    const head=[{...text(dayName(day),'loc_repo'),bold:true},text(records?' '+items.length+' ':' ')];
    if(entries.length)entries.push({rows:[[]]});
    entries.push({rows:[[...head,text('─'.repeat(Math.max(0,columns-size(head))))]]});
    for(const m of items){
      const key='i:mem:'+m.id,kind=clean(m.kind),global=m.scope==='global',decided=typeof m.answer==='string',opened=open.has(key);
      const lead=[{text:'  '},text((m.tier==='durable'?'◆':m.tier==='working'?'◇':'·')+' '),...(kinds?[text(kind,memGroupKey(m.group)||'dim'),text(' '.repeat(wide-measure(kind)+2))]:[])];
      const right=global&&marked?[text('  '+everywhere)]:[],room=Math.max(1,columns-size(lead)-size(right)),title=clean(m.lines[0]).trim();
      const [first,rest]=decided?[clip(title,room),'']:splitRow(title,room,measure);
      const said=[kinds?'':kind,global&&!marked?everywhere:''].filter(Boolean).join(' · ');
      const rows=[[...lead,{...text(first,'loc_repo'),bold:true},text(' '.repeat(Math.max(0,room-measure(first)))),...right]];
      if(decided){const word=label('mem_answer','Chosen')+': ';rows.push([text('        '),text(word),text(clip(clean(m.answer),columns-9-measure(word)),'lvl_g')]);}
      else if(!opened){const on=(rest||m.lines.slice(1).join(' ')).slice(0,4*columns).replace(/\s+/g,' ').trim();if(on)rows.push([text('        '),text(clip(clean(on),columns-9))]);}
      const more=()=>{
        if(waiting)return [[text(LEAD),waiting]];
        const out=[],shown=[decided?first===title?'':title:rest,...m.lines.slice(1)].map(clean),from=shown.findIndex(line=>line.trim());
        for(let i=from;from>=0&&i<shown.length;i++){
          const line=shown[i].trim(),indent=Math.min(shown[i].length-shown[i].trimStart().length,Math.floor(columns/2));
          out.push(...(line?wrapText(line,i===m.answer_at?'lvl_g':'loc_repo',columns,LEAD+' '.repeat(indent)):[[text(LEAD)]]));
        }
        if(said)out.push(...wrapText(said,'dim',columns,LEAD));
        return out;
      };
      entries.push({key,rows,...(waiting||said||rest||m.lines.length>1||first!==title?{lazy:true}:{}),...(opened?{more:more()}:{})});
    }
  }
  if(waiting)entries.push(...(entries.length?[{rows:[[]]}]:[]),{rows:[[waiting]]});
  return entries.length?entries:[{rows:[[text('·')]]}];
}
// 12-27: the SAID popup's list: what the person said in this window, the newest first, each with its time; an answer says so and has what was
// asked under it. One opened (`open`) stands whole. `records` null: the panel's own one while they are read.
function saidEntries({model={},records=null,failed=false,columns=72,cellWidth,open=new Set()}={}){
  const measure=cellWidth||(s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0));
  const styles=model.styles||{},text=(value,key='dim')=>({text:String(value??''),...(styles[key]||{dim:key==='dim'})});
  const clean=s=>String(s??'').replace(/[\x00-\x1f\x7f-\x9f]/g,' '),label=(name,fallback)=>model.labels?.[name]||fallback;
  const wrapText=makeWrapText(measure,text,clean),size=parts=>parts.reduce((n,p)=>n+measure(p.text),0);
  const clip=(value,limit)=>{if(measure(value)<=limit)return value;let out='',used=0;for(const c of value){const w=measure(c);if(used+w>limit-1)break;out+=c;used+=w;}return limit>0?out.trimEnd()+'…':'';};
  const list=(records||(model.said?[{id:'',...model.said}]:[])).filter(r=>r&&typeof r==='object'&&clean(r.text).trim());
  const word=label('said_answer','답'),mark=measure(word)+2,lead=2+7+mark,room=Math.max(8,columns-lead),entries=[];let day='';
  for(const r of list){
    if(records&&String(r.day||'')!==day){day=String(r.day||'');const head=[{...text(day,'loc_repo'),bold:true},text(' ')];
      entries.push({rows:[[]]},{rows:[[...head,text('─'.repeat(Math.max(0,columns-size(head))))]]});}
    const key='i:said:'+r.id,asked=clean(r.asked||'').trim(),flat=clean(r.text).replace(/\s+/g,' ').trim(),opened=open.has(key);
    const before=[{text:'  '},text(clean(r.at).padEnd(7)),text((asked?word:'').padEnd(asked?word.length+2:mark),asked?'zone_request':'dim')];
    const under=[text(' '.repeat(lead))],folded=measure(flat)>room||/\n/.test(String(r.text).trim())||measure('← '+asked)>room&&!!asked;
    const whole=(value,key)=>String(value).trim().split('\n').flatMap(line=>clean(line).trim()?wrapText(clean(line).trimEnd(),key,columns,''.padEnd(lead)):[[]]);
    const said=opened?whole(r.text,'loc_repo'):[[...under,text(clip(flat,room),'loc_repo')]];
    const rows=said.map((row,i)=>i?row:[...before,...row.slice(1)]);
    if(asked)rows.push(...(opened?whole('← '+asked,'dim'):[[...under,text(clip('← '+asked,room))]]));
    entries.push({key,rows,...(folded?{more:[]}:{})});
  }
  if(!records)entries.push({rows:[[text(failed?label('popup_unread','could not read'):'⠏ '+label('popup_loading','loading'))]]});
  return entries.length?entries:[{rows:[[text('·')]]}];
}
// 12-08: the SHELL popup's rows, drawn from the rows the panel already holds (`shells`): each command's mark, name and time,
// then its command, start time and output file (where known, dim) and the last lines of its output, two cells in.
// (12-09: its kind too, as the panel's second row has it: the first row as the panel's, then `kind` before `command`.)
function shellBody({model={},columns=72,cellWidth}={}){
  const measure=cellWidth||(s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0));
  const styles=model.styles||{},text=(value,key='dim')=>({text:String(value??''),...(styles[key]||{dim:key==='dim'})});
  const clean=s=>String(s??'').replace(/[\x00-\x1f\x7f-\x9f]/g,' ');
  const wrapText=makeWrapText(measure,text,clean),out=[];
  for(const j of (Array.isArray(model.shells)?model.shells:[]).filter(j=>j&&typeof j==='object'&&clean(j.name).trim())){
    if(out.length)out.push([]);
    const mark=clean(j.mark)||'·',head=wrapText(clean(j.name)+(clean(j.time)?'  '+clean(j.time):''),'loc_repo',columns,' '.repeat(measure(mark)+1));
    if(head.length)head[0][0]=text(mark+' ',j.mark_key||'dim');
    out.push(...head);
    for(const [word,value] of [['kind',j.kind],['command',j.command],['started',j.started],['output',j.output]])
      if(clean(value).trim())out.push(...wrapText(word+'  '+clean(value),'dim',columns));
    for(const line of Array.isArray(j.lines)?j.lines:[])out.push(...wrapText(clean(line),'loc_repo',columns,'  │ '));
  }
  return out.length?out:[[text('·')]];
}
// 12-29: the popup of the still goals' one row: each of the ones it counts as the panel draws it, at the popup's width; a press on one opens
// it. (One with a route or a check of its own keeps its row in the panel and is not counted.)
// The top row of a goal's popup: the numbers of the other windows that worked on it in the last day (`goal_line.panel_goals`: `worked`), or null.
function goalWorked({goal,model={},columns=72,cellWidth}={}){
  const measure=cellWidth||(s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0)),styles=model.styles||{};
  const clean=s=>String(s??'').replace(/[\x00-\x1f\x7f-\x9f]/g,' '),text=(value,key)=>({text:value,...(styles[key]||{dim:key==='dim'})});
  const all=(Array.isArray(goal?.worked)?goal.worked:[]).filter(e=>e&&typeof e==='object'&&clean(e.tag??'').trim());
  if(!all.length)return null;
  // Every number before the whole of the words; then the short words with as many numbers as fit.
  const words=[model.labels?.goal_worked||'일한 창',model.labels?.goal_worked_short||'일한 창'].map(say=>text(clean(say).trim()+' ','dim'));
  for(const [word,keep] of [[words[0],all.length],...all.map((_,i)=>[words[1],all.length-i])]){
    const row=[word,...all.slice(0,keep).map(e=>({...text(' ['+clean(e.tag).trim()+']',e.key||'dim'),...(e.me===true?{bold:true}:{})})),
      ...(keep<all.length?[text(' +'+(all.length-keep),'dim')]:[])];
    if(row.reduce((n,p)=>n+measure(p.text),0)<=columns)return row;
  }
  return null;
}
function goalsBody({model={},columns=72,cellWidth}={}){
  const measure=cellWidth||(s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0));
  const styles=model.styles||{},text=(value,key='dim')=>({text:String(value??''),...(styles[key]||{dim:key==='dim'})});
  const clean=s=>String(s??'').replace(/[\x00-\x1f\x7f-\x9f]/g,' '),own=[model.routes,model.directions].flatMap(list=>Array.isArray(list)?list:[]);
  const goals=goalsOf(model).still.filter(goal=>!own.some(x=>x&&x.goal===goal.id));
  const cut=(parts,limit)=>{let out='',at=0;const whole=parts.map(p=>p.text).join('');if(measure(whole)<=limit)return parts;
    for(const c of whole){if(at+measure(c)>limit-1)break;out+=c;at+=measure(c);}return [{...parts[0],text:out.trimEnd()+'…'}];};
  const row=stillGoalRow(goals,{text,measure,clean,t:(key,words)=>model.labels?.[key]||words,cut,width:columns});
  return goals.map(goal=>({id:goal.id,parts:row(goal)}));
}
// 12-14: the SCHEDULED popup's rows, from the rows the panel already holds: each reservation's mark, name and
// elapse, then its state word, its source and the evidence it was tied to its session by.
function scheduledBody({model={},columns=72,cellWidth}={}){
  const measure=cellWidth||(s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0));
  const styles=model.styles||{},text=(value,key='dim')=>({text:String(value??''),...(styles[key]||{dim:key==='dim'})});
  const clean=s=>String(s??'').replace(/[\x00-\x1f\x7f-\x9f]/g,' ');
  const wrapText=makeWrapText(measure,text,clean),out=[];
  for(const j of (Array.isArray(model.scheduled)?model.scheduled:[]).filter(j=>j&&typeof j==='object'&&clean(j.name).trim())){
    if(out.length)out.push([]);
    const mark=clean(j.mark)||'·',head=wrapText(clean(j.name)+(clean(j.when)?'  '+clean(j.when):''),'loc_repo',columns,' '.repeat(measure(mark)+1));
    if(head.length)head[0][0]=text(mark+' ',j.mark_key||'dim');
    out.push(...head);
    for(const [word,value] of [['state',j.word],['source',j.source],['evidence',j.evidence]])
      if(clean(value).trim())out.push(...wrapText(word+'  '+clean(value),'dim',columns));
  }
  return out.length?out:[[text('·')]];
}
// 12-18: the finished-results popup's rows, from the routes the panel already holds: every
// finished result not yet closed (the newest two the panel shows as rows included), newest
// first, each its outcome mark and word, its title, its time and its ✕ button at the right
// end. `out.ids` stands beside the rows: the route each row closes.
function resultsBody({model={},columns=72,cellWidth,configuration={}}={}){
  const measure=cellWidth||(s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0));
  const styles=model.styles||{},text=(value,key='dim')=>({text:String(value??''),...(styles[key]||{dim:key==='dim'})});
  const clean=s=>String(s??'').replace(/[\x00-\x1f\x7f-\x9f]/g,' ');
  const plainBtn=model.no_color===true||configuration.theme==='mono'||(model.colors??256)<256;
  const button=value=>plainBtn?text('['+value+']','loc_repo'):{...text(' '+value+' ','loc_repo'),role:'button'};
  const routes=Array.isArray(model.routes)?model.routes:[];
  const counted=routes.slice(0,Math.max(0,model.route_count??routes.length));
  const finished=routes.slice(counted.length)
    .filter(r=>r&&typeof r==='object'&&r.state==='done'&&r.outcome&&typeof r.id==='string'&&r.id)
    .sort((a,b)=>((b.result_at||0)-(a.result_at||0)));
  const out=[];out.ids=[];
  for(const r of finished){
    const failed=r.outcome_key==='g_dead',mark=text(failed?'✕':'✓',failed?'g_dead':'lvl_g');
    const btn=button('✕'),time=clean(r.elapsed||'').trim();
    const tail=(time?measure(time)+1:0)+1+measure(clean(btn.text));
    // (a title too long for the row is cut before the button, never over it)
    const head=[mark,text(' '),text(clean(r.outcome),r.outcome_key||'lvl_g'),text(' · ','dim')];
    const room=Math.max(1,columns-tail-head.reduce((n,p)=>n+measure(clean(p.text)),0));
    const title=[...clean(r.title||r.id)];
    let kept='',used=0;
    for(const c of title){const w=measure(c);if(used+w>room)break;kept+=c;used+=w;}
    if(kept.length<title.length&&room>4)kept=[...kept].slice(0,room-1).join('')+'…';
    const lead=[...head,text(kept,'loc_repo')];
    const leadW=lead.reduce((n,p)=>n+measure(clean(p.text)),0);
    out.push([...lead,text(' '.repeat(Math.max(1,columns-leadW-tail))),...(time?[text(time,'dim')]:[]),btn].filter(p=>p.text));
    out.ids.push(r.id);
  }
  return out.length?out:[[text('·')]];
}
// 11-15 (popup design E): what the MESSAGES popup shows, the requests this session sent or received and the recent messages, from the values
// the panel already holds. 12-22 (the person: "하팅 패널을 열어서 요청 히스토리가 잘 구분이 안되네", then the picked sketch "목록으로"): as the
// entries of the list screen the STATUS and BACKLOG popups have (`status-list.cjs` lays them out and moves over them), no longer every text whole
// one after another. In order: the discussions (12-16, whole as they were), then the groups that have something, each under its name and count:
// what waits for this session's answer, what it waits for, what is finished, the messages (newest first). A request is two rows: the way it
// went, the other session's number in its harness's color, its title, its state (yellow only where this session still has to answer) and its age;
// then its latest answer, else the first words of its body. A message is one row. `open` holds the keys of the ones the person has open: only
// their rows are made (`more`; the others say `lazy`, that there is something to open), each behind a bar: whatever the head row does not say
// (the parties, the number and its revision, the delivery in one line; WORK and LAST where they say more), every answer, and the text whole.
// Keys: `h:discussion:<id>`, `i:<request id>`, `i:m:<message>`.
// 12-22 (the person: "토론이 패널에서 닫혀있으면 내가 볼길이 없는데", then the picked sketch): under them all, folded, what closed in the last
// seven days and is not above any more (`past`, the host's own reading: `{items, rows, whole, open, most, reading, unread}`, null where there
// is none): `▸ 지난 것 6 · 최근 7일 · 토론 2 ───` (`h:past`), open one row each, newest first (`i:past:<id>`), a discussion's conclusion on a
// second; `+N more ▸` (`a:past`) past the most shown. One opened has the rows it had above, a discussion's as a running one's.
function messagesEntries({model={},columns=72,cellWidth,open=new Set(),configuration={},past=null}={}){
  const measure=cellWidth||(s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0));
  const styles=model.styles||{},text=(value,key='dim')=>({text:String(value??''),...(styles[key]||{dim:key==='dim'})});
  const clean=s=>String(s??'').replace(/[\x00-\x1f\x7f-\x9f]/g,' '),label=(name,fallback)=>model.labels?.[name]||fallback;
  const wrapText=makeWrapText(measure,text,clean),size=parts=>parts.reduce((n,p)=>n+measure(clean(p.text)),0);
  const clip=(value,limit)=>{const s=clean(value);if(measure(s)<=limit)return s;let out='',used=0;for(const c of s){const w=measure(c);if(used+w>limit-1)break;out+=c;used+=w;}return limit>0?out+'…':'';};
  const entries=[],list=value=>Array.isArray(value)?value:[];
  // 12-16: the discussions first, each read by time (the panel's box, `discussions`, opened whole; read only): `⇄ 토론 rq-… · 마감 14:35 · 18분`,
  // the number row as the box draws it, then one row a step (`14:09 [c2] 일부 답 · …`, the follow-up `14:12 [74] 추가 확인 → [c2]`), then whose
  // turn is next, or once it ended its conclusion, dissent and evidence whole (12-16: a synthesis the opener wrote, whole, under `종합`; the
  // timeline has its step), and the opening's body. Its request rows are not repeated below. (12-22: chosen, its title has the list's mark in front.)
  const discussions=discussionsOf(model);
  const number=e=>{const h=/^hb_(claude|codex|opencode)$/.exec(e.key||'');
    return {...text('['+clean(e.tag)+']',e.key||'dim'),...(e.me===true?{bold:true,role:'peer'}:h?{role:'harness-name',harness:h[1],peer:true}:{role:'peer'})};};
  const entry=e=>e&&typeof e==='object'&&clean(e.tag).trim()?e:null;
  const numbers=list=>list.filter(entry).flatMap((e,i)=>[...(i?[text(' ')]:[]),number(e)]);
  const apart=()=>{if(entries.length)entries.push({rows:[[]]});};
  // (`columns`: the rows' own width; `title`: with its title over them)
  const discussionRows=(d,columns,title=true)=>{
    const out=[];
    const popup=d.popup&&typeof d.popup==='object'?d.popup:{},mark=clean(d.mark).trim()||(d.done===true?'✓':'⇄');
    const titled=wrapText(clean(d.title).trim()||d.id,'loc_repo',Math.max(6,columns-2),'  ').map(row=>row.map(p=>({...p,bold:true})));
    if(titled.length)titled[0]=[text(mark,mark==='✓'?'lvl_g':mark==='✕'?'lvl_r':'zone_request'),text(' '),...titled[0].slice(1)];
    if(title)out.push(...titled);
    if(clean(popup.head).trim())out.push(...wrapText(clean(popup.head).trim(),'dim',columns,''));
    const opener=entry(d.opener),members=(Array.isArray(d.members)?d.members:[]).filter(entry);
    if(opener||members.length)out.push([...(opener?[number(opener),text('  '),text('─','dim'),...(members.length?[text(' ')]:[])]:[]),...numbers(members)]);
    for(const m of members){
      const delivery=clean(m.delivery?.text).trim();
      if(!delivery)continue;
      const peer=number(m),lead=' '.repeat(measure(peer.text)+1);
      const rows=wrapText(delivery,'dim',columns,lead);
      rows[0]=[peer,text(' '),...rows[0].slice(1)];
      out.push(...rows);
    }
    for(const step of (Array.isArray(popup.timeline)?popup.timeline:[]).filter(x=>x&&typeof x==='object')){
      const who=entry(step.who),lead=[text((clean(step.when).trim()||'     ')+' ','dim'),...(who?[number(who),text(' ')]:[])];
      const to=Array.isArray(step.to)&&step.to.some(entry)?[text(' → ','dim'),...numbers(step.to)]:[];
      const rows=wrapText(clean(step.text),step.key||'loc_repo',columns,' '.repeat(lead.reduce((n,p)=>n+measure(clean(p.text)),0)));
      if(!rows.length){out.push([...lead,...to]);continue;}
      rows[0]=[...lead,...rows[0].slice(1),...to];
      out.push(...rows);
    }
    const next=d.done!==true&&d.next&&typeof d.next==='object'?d.next:null;
    if(next)out.push([text(clean(next.label||'').trim()+' ','lvl_y'),...numbers(Array.isArray(next.who)?next.who:[]),text(' '+clean(next.word).trim(),'lvl_y')]);
    for(const l of (Array.isArray(popup.lines)?popup.lines:Array.isArray(d.lines)?d.lines:[]).filter(l=>l&&typeof l==='object'&&clean(l.text).trim()))
      out.push(...wrapText(clean(l.label||'').trim()+' '+clean(l.text).trim(),l.evidence===true?'dim':'loc_repo',columns,''));
    // (its indents kept, at most half the width, and one empty row where it has a blank line between paragraphs)
    const synthesis=(Array.isArray(popup.synthesis)?popup.synthesis:[]).filter(value=>typeof value==='string');
    if(synthesis.some(value=>clean(value).trim())){
      out.push([text(clean(popup.synthesis_label||'').trim()||'·','dim')]);
      for(const value of synthesis){
        const line=clean(value),indent=Math.min(line.length-line.trimStart().length,Math.floor(columns/2));
        out.push(...(line.trim()?wrapText(line.trimStart(),'loc_repo',columns,'  '+' '.repeat(indent)):[[]]));
      }
    }
    const body=Array.isArray(popup.body)?popup.body:[];
    if(body.length){
      out.push([text(clean(popup.body_label||'').trim()||'·','dim')]);
      for(const value of body)out.push(...wrapText(value,'loc_repo',columns));
      if(popup.body_more)out.push([text('  …')]);
    }
    return out;
  };
  for(const d of discussions){apart();entries.push({key:'h:discussion:'+d.id,rows:discussionRows(d,columns)});}
  // The other session's number in its harness's color; where no hue is shown (mono, eight colors, NO_COLOR) the opened rows name the harness.
  const bare=veil(configuration,{colors:model.colors??256,noColor:model.no_color===true})===null;
  // (one with no number reads by its name, at most 16 cells of it: a message's opened row has it whole)
  const NAME=16,who=(name,harness)=>{const hue=/^(claude|codex|opencode)$/.test(harness)?'hb_'+harness:'dim',tag=/^\[(.+)\]$/.exec(clean(name).trim());
    return tag?[text('['),text(tag[1],hue),text(']')]:[text(clip(clean(name).trim(),NAME),hue)];};
  // A head row: the way, the number (and `repo`, another repository's name), the title cut to its room, the state and the time at the right end.
  // Short of cells the repository goes, then the time; `cut`, `repo` and `when` say what the row left out, for the opened rows.
  const headRow=({way,name,repo='',title,state,when=''})=>{
    const right=on=>[...(state.text?[state]:[]),...(on&&when?[text((state.text?'  ':'')+' '.repeat(Math.max(0,3-measure(when)))+when)]:[])];
    const left=some=>[{text:'  '},...way,text(' '),...name,...(some&&repo?[text(' '+repo)]:[]),text(' ')];
    const forms=[[true,true,16],[false,true,8],[false,false,-Infinity]].map(([some,on,least])=>({some,on,least,room:columns-size(left(some))-size(right(on))-2}));
    const {some,on,room}=forms.find(f=>f.room>=f.least),shown=clip(title.text,Math.max(0,room)),head=left(some),end=right(on);
    return {row:[...head,{...title,text:shown},text(' '.repeat(Math.max(0,columns-size(head)-measure(shown)-size(end)))),...end],
      cut:shown!==clean(title.text),repo:some?'':repo,when:on?'':when};
  };
  const LEAD='    │ ',bar=(value,key)=>wrapText(value,key,columns,LEAD);
  const item=(key,rows,more)=>({key,rows,lazy:true,...(open.has(key)?{more:more()}:{})});
  const group=(name,items)=>{
    if(!items.length)return;
    const head=[{...text(name,'loc_repo'),bold:true},text(' '+items.length+' ')];
    apart();entries.push({rows:[[...head,text('─'.repeat(Math.max(0,columns-size(head))))]]},...items);
  };
  // A request's details are `[label, value, tone]` in the backend's own words; the first, with no label, is `<from> → <to> · <number>`.
  const L=Object.fromEntries([['revision','REV'],['delivery','DELIVERY'],['work','WORK'],['last','LAST'],['reports','REPORTS']].map(([name,word])=>[name,label('request_label_'+name,word)]));
  // (`bold`: its title; a past one's is not)
  const requestParts=(q,bold=true)=>{
    const mine=q.side?q.side==='in':q.way==='←'||q.kind==='request-in',details=list(q.details).filter(Array.isArray),of=name=>details.filter(d=>d[0]===name).map(d=>String(d[1]??''));
    const closed=q.glyph==='✓'||q.glyph==='✕',way=q.way==='→'||q.way==='←'?q.way:mine?'←':'→',refused=q.kind==='request-rejected'||q.glyph==='✕';
    // (an answered one's `✓` leaves its way to its state, `답함` or `답 옴`; a refused or withdrawn one keeps the arrow after its `✕`)
    const mark=q.glyph==='✓'?[text('✓','lvl_g')]:refused?[text('✕','lvl_r'),text(' '),text(way,'zone_request')]:[text(way,'zone_request')];
    const state=refused?text(q.status,'lvl_r'):closed?text(mine?label('request_row_answered','answered'):label('request_row_replied','replied'))
      :mine?text(q.state==='partial'?label('request_row_partial','partly answered'):label('request_row_open','to answer'),'lvl_y'):text(q.status_head||q.status,'loc_repo');
    const harness=clean(q.paint?.harness?.text||q.harness).trim();
    const head=headRow({way:mark,name:who(q.who,harness),repo:clean(q.repo).trim(),
      title:{...text(q.title||q.id,'loc_repo'),...(bold?{bold:true}:{})},state,when:clean(q.age).trim()});
    // The second row: the latest answer without its count and kind, else the body's first point, else its first words.
    const answer=of(L.reports).at(-1),lines=list(q.body).map(line=>clean(line).trim()).filter(line=>line&&!line.startsWith('|'));
    const said=answer!==undefined?label(mine?'request_row_mine':'request_row_theirs',mine?'My answer':'Answer')+': '+answer.replace(/^\d+ (?:\S+ · (?=.))?/,'')
      :(lines.find(line=>/^[-*•] \S/.test(line))||lines[0]||'').replace(/^(?:[-*•]|#+) /,'');
    const more=()=>{
      const rows=head.cut?bar(q.title,'loc_repo').map(([lead,...row])=>[lead,...row.map(p=>({...p,bold:true}))]):[];
      const parties=of('').join(' · '),revision=of(L.revision).join(' · '),line=[parties+(revision?(parties?' ':'')+L.revision+' '+revision:''),...of(L.delivery),bare?harness:'',head.repo];
      rows.push(...bar(line.filter(Boolean).join(' · '),'dim'));
      for(const [name,value,tone] of details){
        if(['',L.revision,L.delivery,L.reports].includes(name)||name===L.work&&value===q.status||name===L.last&&value===q.age&&!head.when)continue;
        rows.push(...bar(name+': '+String(value??''),({lvl_r:'lvl_r',lvl_g:'lvl_g',dim:'dim'})[tone]||'loc_repo'));
      }
      for(const value of of(L.reports))rows.push(...bar(value,'loc_repo'));
      // (11-15: a body's markdown tables come drawn by Fleet as aligned rows; its other lines wrap, an empty one parts its paragraphs.)
      const body=[];
      for(const value of Array.isArray(q.body_parts)?q.body_parts:list(q.body)){
        if(Array.isArray(value))body.push([text(LEAD),...value.filter(part=>part&&typeof part==='object').map(part=>({...part,text:clean(part.text)}))]);
        else if(clean(value).trim())body.push(...bar(value,'loc_repo'));
        else if(body.length&&body.at(-1).length>1)body.push([text(LEAD)]);
      }
      while(body.length&&body.at(-1).length===1)body.pop();
      if(body.length)rows.push([text(LEAD)],...body);
      if(q.body_more)rows.push([text(LEAD+'…')]);
      return rows;
    };
    return {row:head.row,said,more};
  };
  const under=said=>said?[[text('        '),text(clip(said,columns-9))]]:[];
  const requestItem=q=>{const {row,said,more}=requestParts(q);return item('i:'+q.id,[row,...under(said)],more);};
  const requests=withoutDiscussions(model.requests,discussions).filter(q=>q&&typeof q.id==='string');
  const done=q=>q.kind==='request-done'||q.kind==='request-rejected',asked=q=>q.kind==='request-in';
  group(label('requests_answer','To answer'),requests.filter(asked).map(requestItem));
  group(label('requests_wait','Waiting'),requests.filter(q=>!asked(q)&&!done(q)).map(requestItem));
  group(label('requests_done','Done'),requests.filter(done).map(requestItem));
  const keys=new Set();
  group(label('requests_messages','Messages'),list(model.messages).filter(m=>m&&typeof m==='object').reverse().map(m=>{
    const whole=String(m.text||m.body||''),delivery=Array.isArray(m.delivery)&&m.delivery[0]?m.delivery:null,harness=clean(m.harness).trim();
    let key='i:m:'+[m.at||m.when||'',m.way,clean(m.who)].join(':');while(keys.has(key))key+="'";keys.add(key);
    const head=headRow({way:[text(m.way,m.way==='←'?'lvl_g':'loc_repo')],name:who(m.who,harness),title:text(m.body||whole,'loc_repo'),
      state:delivery?text(delivery[2]||delivery[0],delivery[1]||'dim'):text(''),when:clean(m.when).trim()});
    return item(key,[head.row],()=>[...bar([measure(clean(m.who).trim())>NAME?clean(m.who).trim():'',bare?harness:'',clean(m.kind).trim(),head.when,delivery?delivery[0]:''].filter(Boolean).join(' · '),'dim'),...bar(whole,'loc_repo')]);
  }));
  if(past){
    const word=(name,fallback,n='')=>label(name,fallback).replace('{n}',String(n)),unread=label('popup_unread','could not read');
    const items=list(past.items),talks=items.filter(p=>p.talk).length;
    const facts=past.items?[items.length,word('requests_past_days','last 7 days'),...(talks?[word('requests_past_talks','discussions {n}',talks)]:[])].join(' · '):past.unread?'· '+unread:'⠏';
    const line=mark=>{const head=[text(mark+' '),{...text(word('requests_past','Past'),'loc_repo'),bold:true},text(' '+facts+' ')];
      return [[...head,text('─'.repeat(Math.max(0,columns-size(head))))]];};
    apart();entries.push({key:'h:past',group:'past',fold:true,rows:line('▸'),alt:line('▾')});
    const shown=past.open?items.slice(0,past.most):[];
    for(const {id} of shown){
      const p=past.rows[id];if(!p)continue;
      const key='i:past:'+id,whole=past.whole[id],later=[[text(LEAD+(whole===null?unread:'⠏'))]];
      if(!p.talk){entries.push(item(key,[requestParts(p,false).row],()=>whole?requestParts(whole,false).more():later));continue;}
      const head=headRow({way:[text('⇄','zone_request')],name:list(p.who).filter(entry).flatMap((e,i)=>[...(i?[text(' ')]:[]),text('['),text(clean(e.tag),e.key||'dim'),text(']')]),
        title:{...text(p.title||id,'loc_repo'),bold:true},state:text(p.state),when:clean(p.when).trim()});
      entries.push(item(key,[head.row,...under(p.said)],()=>whole?[...(head.cut?bar(p.title,'loc_repo').map(([lead,...row])=>[lead,...row.map(part=>({...part,bold:true}))]):[]),
        ...discussionRows(whole,Math.max(1,columns-size([text(LEAD)])),false).map(row=>[text(LEAD),...row])]:later));
    }
    const rest=items.length-shown.length,missing=shown.some(({id})=>past.rows[id]===undefined);
    if(past.open&&(missing||!past.items))entries.push({rows:[[text('  '+(past.unread?unread:'⠏'))]]});
    if(past.open&&past.items&&rest>0)entries.push({key:'a:past',group:'past:more',rows:[[{text:'  '},text(word('requests_past_more','+{n} more',rest)+' ▸')]]});
  }
  return entries.length?entries:[{rows:[[text('·')]]}];
}
// 11-18: the ROUTE popup's first screen, before its own reading comes: the panel's route box (this same `render`'s
// one drawing, from the routes the panel already holds) laid at the popup's width, its box sides and the panel's
// own sides taken off. The requests and messages are left out of the model (the popup's table has no such rows);
// the rows are the box's between its top and bottom lines. A press on a route's row is `['route', id]`, as the
// popup's table gives it; the box's title press and any other are not the popup's. `null` where the box did not
// draw (no routes) or its rows are not the shape this strips (the popup then keeps its own spinner).
function routesBody({model={},columns=72,cellWidth,configuration,background=''}={}){
  columns=Math.max(1,Math.min(200,Math.trunc(Number(columns))||72));
  // (12-16: every route, a framed one whose direction box stands on the panel as well: `directions` are left out.)
  const v=render({frame:0,width:columns+8,height:200,side:true,fill:true,model:{...model,requests:[],messages:[],directions:[]},configuration,cellWidth,background,state:'idle'});
  const area=v&&v.routeArea;if(!area)return null;
  const top=area.top+1,source=v.rows.slice(top,area.bottom);
  if(!source.length)return null;
  const rows=[];
  for(const row of source){
    if(!Array.isArray(row)||row.length<7)return null;
    // The panel's own sides (`│`, ` `) and the box's (`│ `, ` │`) stand in these pieces; any other shape is not stripped.
    if(row.slice(0,3).map(part=>part.text).join('')!=='│ │ '||row.slice(-3).map(part=>part.text).join('')!==' │ │')return null;
    const inner=row.slice(3,-3).map(({beat,spin,blink,...part})=>part);
    while(inner.length&&/^ *$/.test(inner[inner.length-1].text))inner.pop();
    rows.push(inner);
  }
  const hits=[],routes=[];
  for(const h of v.hits){
    if(h.row<top||h.row>=area.bottom||typeof h.action!=='string')continue;
    const m=/^popup:ROUTE:(.+)$/.exec(h.action);if(!m)continue;
    hits.push({row:h.row-top,left:0,right:columns-1,action:['route',m[1]]});
    if(!routes.includes(m[1]))routes.push(m[1]);
  }
  return {rows,hits,routes};
}
// 11-19 (the person: "라우트를 눌렀을때 fleet에서 처럼 스테이지별 단계가 시각화되었으면 한다"; 11-27 the remaining two of #1760): the ROUTE popup's first
// screen for a route pressed on the panel, before its own reading (Fleet's route page) comes. Where the panel holds the page's frame's values (a leg
// band of six legs at most, `routeFramed`), it is that page's frame, `draw_route_detail(fit=True)`, in the cells the reading fills (the reading stands
// it first when the whole page fits the answer, `session_shell._route_page_answer`): the head (`repo/ › [tag] › title  age · N legs · word`), the legs'
// band (its stage line the producer's own count, `band.stage`), the picked leg's panel and title, the stage boxes (`_stage_grid(fit=True)`: a snake of
// at most six a row, each as tall as its own value lines, `▶ ◀ ▼` between), the frame closing under them; a value the panel does not hold is an empty
// place (`·`). The panel holds no flow level, so the stages stand one a step: what only the reading has (a parallel pair, a loop, the owner's raw strip,
// stages past the sixteen held) moves the rows under the band's panel title, never the head, the band or the top edge. Else it is the first screen as
// it was before 11-27, cell for cell: the top rule, the legs' short boxes, the stage boxes as tall as the tallest; a route with no stage line (the owner
// alone, a unit's) is `null` there (the popup keeps the panel's box). The head ends in the form word `team` where it has always said it, never `staged`.
// A value cut to its place ends in `…`. Returns `{rows,hits:[],routes}` as `routesBody` does. It does not move (no beat).
function bandsOf(route){const b=Array.isArray(route&&route.bands)?route.bands.filter(x=>x&&typeof x==='object'):[];return b.length&&b.length<=6?b:null;}
function routeFramed({model={},id}={}){return !!bandsOf((Array.isArray(model.routes)?model.routes:[]).find(r=>r&&typeof r==='object'&&String(r.id)===String(id)));}
function routePageFirst({model={},id,columns=72,cellWidth,configuration,background=''}={}){
  columns=Math.max(1,Math.min(200,Math.trunc(Number(columns))||72));
  const list=Array.isArray(model.routes)?model.routes.filter(r=>r&&typeof r==='object'&&r.id):[];
  const route=list.find(r=>String(r.id)===String(id));
  if(!route)return null;
  const bands=bandsOf(route),F=!!bands;
  const stages=Array.isArray(route.stages)?route.stages.filter(s=>s&&typeof s==='object'):[];
  if(!F&&(route.unit_route===true||String(route.shape||'')==='one-shot-owner'||!stageLinedOf({...route,stages})))return null;
  const cfg={...defaults,...configuration},styles=model.styles||{};
  // (a text is a string or a number; anything else, an object of any shape, is no text)
  const clean=s=>(typeof s==='string'?s:typeof s==='number'?String(s):'').replace(/[\x00-\x1f\x7f-\x9f]/g,' ');
  const measure=cellWidth||(s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0));
  const hued=model.no_color!==true&&cfg.theme!=='mono'&&(model.colors??256)>=256;
  const ink=key=>key&&hued?key:'loc_repo';
  // A Fleet key the panel has no style for reads in the panel's own two: its dim words dim, the rest in the body color.
  const keyOf=key=>{key=typeof key==='string'?key:'';return styles[key]?key:/^(dim|line|title_dim|tag_b|branch_s|d)$/.test(key)||!key?'dim':'loc_repo';};
  // A band's pieces of text: only `[text, key]` pairs whose text is a string (anything else is no piece).
  const piecesOf=parts=>(Array.isArray(parts)?parts:[]).filter(p=>Array.isArray(p)&&typeof p[0]==='string').map(([t,key])=>[t,keyOf(key)]);
  // The drawing is a grid of cells (one character and its style key each), written into by place, read back as parts (Fleet's `CellGrid.put`).
  const grid=[];
  const rowAt=y=>{while(grid.length<=y)grid.push(new Array(columns).fill(null));return grid[y];};
  const put=(x,y,value,key,limit=columns)=>{
    const row=rowAt(y),right=Math.min(limit,columns);
    for(const c of clean(value)){
      const w=measure(c);if(w<=0&&F)continue;if(x+w>right)break;
      if(x>=0){row[x]={c,key};for(let i=1;i<w;i++)row[x+i]={c:'',key};}
      x+=w;
    }
    return x;
  };
  const cellAt=(x,y)=>{const c=(grid[y]||[])[x];return c?c.c:' ';};
  const size=value=>measure(clean(value));
  const width=parts=>parts.reduce((n,[t])=>n+size(t),0);
  const cut=(value,room)=>{let out='',used=0;for(const c of clean(value)){const w=measure(c);if(used+w>room)break;out+=c;used+=w;}return out;};
  // Fleet's own cut (`grid.clip_cells`): a value that fits stays, one that does not ends in `…` within the room.
  const clip=(value,room)=>{const s=clean(value);if(size(s)<=room)return s;let out='',used=0;for(const c of s){const w=measure(c);if(used+w>room-1)break;out+=c;used+=w;}return out+'…';};
  // Python's `round` (half to even), as the stage rule's fill uses it.
  const pyRound=v=>{const r=Math.round(v);return Math.abs(v%1)===0.5&&r%2!==0?r-1:r;};
  const segs=(x,y,parts,limit)=>{for(const [value,key] of parts)x=put(x,y,value,key,limit);return x;};
  // (Fleet's `_outline` in the frame; before 11-27 the box's top and bottom lines as one string each, which a box under two cells shows)
  const outline=(x,y,w,h,key)=>{
    if(F)for(let xx=x+1;xx<x+w-1;xx++){put(xx,y,'─',key);put(xx,y+h-1,'─',key);}
    else{put(x,y,'┌'+'─'.repeat(Math.max(0,w-2))+'┐',key);put(x,y+h-1,'└'+'─'.repeat(Math.max(0,w-2))+'┘',key);}
    for(let yy=y+1;yy<y+h-1;yy++){put(x,yy,'│',key);put(x+w-1,yy,'│',key);}
    if(F){put(x,y,'┌',key);put(x+w-1,y,'┐',key);put(x,y+h-1,'└',key);put(x+w-1,y+h-1,'┘',key);}
  };
  const stat=s=>s.mark==='✓'?'done':s.mark==='●'?'active':s.mark==='✕'?'failed':'todo';
  const MARK={done:['✓','lvl_g'],active:['●','g_work'],failed:['✕','g_dead'],todo:['·','dim']};
  const BAND_H=4,GAP=4,LW=7,right=columns-2,panelLeft=2,panelRight=right-2,panelY=BAND_H+2;
  let top=panelY+1;
  if(F){
    // The head: `╔═ repo/ › [tag] › <title>  <age> · N legs · <word> ═══╗`, as `_route_band_head` and `draw_route_detail` write it.
    const repo=clean(route.head_repo).trim(),tag=clean(route.session_tag).trim(),age=clean(route.age).trim()||'·';
    const count=Number.isInteger(route.legs)?route.legs:Array.isArray(route.chain)?route.chain.length:0;
    const trailer=bands.some(b=>b.kind==='gate')
      ?'  '+age+' · '+(Array.isArray(route.chain)?route.chain:[]).filter(l=>l&&String(l.name)!=='frame').length+' leg · human gate answered'
      :'  '+age+' · '+count+' leg'+(count===1?'':'s');
    const form=clean(route.kind_form).trim();
    // (a team route's first screen keeps the form word it has always said; a unit or solo route's says the reading's shape word)
    const word=form==='team'?'team':form?clean(route.shape).trim():stageLeadOf(route);
    const head=[[' ',null],...(repo?[[repo,'dim'],[' › ','dim']]:[]),...(tag?[['[','dim'],[tag,'loc_repo'],[']','dim'],[' › ','dim']]:[]),
      [clean(route.title||'').trim()?clean(route.title):'·','loc_repo'],[trailer,'dim'],...(word?[[' · '+word,'dim']]:[]),[' ',null]];
    const titleEnd=Math.min(right-1,2+width(head));
    for(let xx=1;xx<right;xx++)if(xx<2||xx>=titleEnd)put(xx,0,'═','dim');
    segs(2,0,head,right-1);
    // The legs' band: a box a leg, its name and mark on the top line, the stage that matters now and the leg's own lines inside.
    const found=bands.findIndex(b=>b.st==='active'),selected=found>=0?found:bands.length-1;
    const bandW=Math.min(44,Math.floor((right-6-GAP*(bands.length-1))/bands.length));
    let centre=3+Math.floor(bandW/2);
    // `_current_leg` from the producer's count (`band.stage`: the stage's words, state and place, how many are done of how many).
    const stageOf=band=>{const at=band.stage;return at&&typeof at==='object'&&typeof at.n==='string'&&[at.at,at.done,at.of].every(Number.isInteger)
      &&at.at>=0&&at.at<at.of&&at.of>0&&at.done>=0&&at.done<=at.of?at:null;};
    const currentLeg=(x0,yy,room,at)=>{
      const st=['done','active','failed'].includes(at.st)?at.st:'todo',hue='stg'+((Number.isInteger(at.box)?at.box:at.at)%5)+'_on',limit=x0+Math.max(0,room);
      let xx=put(x0,yy,clip(at.n,Math.max(0,room)),st==='failed'?'lvl_r':ink(hue),limit);
      if(st!=='active')xx=put(xx+1,yy,MARK[st][0],MARK[st][1],limit);
      xx=put(xx+2,yy,(at.at+1)+'/'+at.of,'loc_repo',limit)+1;  // the route's count (`session_line.stage_at`), as every route display writes it
      const cells=Math.max(0,Math.min(12,limit-xx)),fill=pyRound(cells*at.done/at.of);
      for(let i=0;i<cells;i++)xx=put(xx,yy,i<fill?'━':'─',i<fill?ink(hue):'dim');
    };
    bands.forEach((band,index)=>{
      const bx=3+index*(bandW+GAP),status=clean(band.st).trim()||'todo',gate=band.kind==='gate',picked=index===selected,edge=picked?'loc_repo':'dim';
      const mark=MARK[status]||['·','dim'];
      const tail=status==='active'?[[' ',null],['●','g_work'],[' running ','loc_repo']]:[[' '+mark[0]+' ',mark[1]],[(clean(band.verdict).trim()?clean(band.verdict):status)+' ','loc_repo']];
      const tailX=bx+bandW-1-width(tail);
      outline(bx,1,bandW,BAND_H,edge);
      segs(bx+2,1,[...(gate?[[' ◑ ','tag_steward']]:[[' ',null]]),[clip(band.n||'·',Math.max(4,bandW-6-(gate?3:1)-width(tail))),'loc_repo'],[' ',null]],tailX);
      segs(tailX,1,tail);
      const at=band.kind==='leg'?stageOf(band):null;
      [...(at?[null]:[]),...(Array.isArray(band.lines)?band.lines.filter(Array.isArray):[])].slice(0,BAND_H-2).forEach((parts,k)=>{
        if(parts!==null)return segs(bx+2,2+k,piecesOf(parts),bx+bandW-1);
        const end=bx+bandW-2,labelRoom=Math.max(0,end-(bx+2));
        const labelEnd=put(bx+2,2+k,labelRoom>=LW?'stage'.padEnd(LW):clip('stage',labelRoom),'dim',end);
        currentLeg(labelEnd,2+k,Math.max(0,end-labelEnd),at);
      });
      if(index)put(bx-Math.floor(GAP/2)-1,1+Math.floor(BAND_H/2),'▶','dim');
      if(picked){centre=bx+Math.floor(bandW/2);put(centre,BAND_H,'┬',edge);put(centre,BAND_H+1,'│',edge);}
    });
    if(clean(route.after).trim())put(3+bands.length*(bandW+GAP)-GAP+3,2,clean(route.after),'dim',right);
    // The picked leg's panel: its title on the top edge (left, or right of the band's stem where it would reach it).
    put(panelLeft,panelY,'┌','dim');put(panelRight,panelY,'┐','dim');
    const title=[[' ',null],...piecesOf(bands[selected].title),[' ',null]],tw=width(title);
    const tx=panelLeft+2+tw<centre-1?panelLeft+2:centre+2,tEnd=Math.min(panelRight-1,tx+tw);
    for(let xx=panelLeft+1;xx<panelRight;xx++)if(xx!==centre&&(xx<tx||xx>=tEnd))put(xx,panelY,'─','dim');
    segs(tx,panelY,title,panelRight-1);
    put(centre,panelY,'┴','loc_repo');
  }else{
    // The top rule as before 11-27: `╔═ <title>  <age> · N legs · <form> ═══╗` (the route's `kind_form`, else the shape's own word without `staged`).
    const legs=Array.isArray(route.chain)?route.chain.filter(l=>l&&typeof l==='object'):[];
    const tail=[route.elapsed,legs.length?legs.length+' leg'+(legs.length===1?'':'s'):'',clean(route.kind_form).trim()||stageLeadOf(route)].map(v=>clean(v).trim()).filter(Boolean).join(' · ');
    const tailText=tail?'  '+tail+' ':' ';
    put(0,0,'╔═ ','dim');
    let xx=put(put(3,0,cut(route.title||route.id,Math.max(0,columns-4-size(tailText))),'loc_repo'),0,tailText,'dim',columns-1);
    while(xx<columns-1)xx=put(xx,0,'═','dim',columns-1);
    put(columns-1,0,'╗','dim');
    // The legs' band: a short box a leg, its name and its mark, in a snake (`▶`/`◀` between boxes, `▼` between rows).
    top=1;
    if(legs.length){
      const per=Math.max(1,Math.min(legs.length,6,Math.floor((columns+GAP)/(14+GAP)))),w=Math.max(8,Math.min(44,Math.floor((columns-GAP*(per-1))/per)));
      const at=i=>{const r=Math.floor(i/per),k=i%per;return {x:(r%2===0?k:per-1-k)*(w+GAP),y:1+r*4,row:r};};
      for(let i=0;i+1<legs.length;i++){const a=at(i),b=at(i+1);put(a.row!==b.row?a.x+Math.floor(w/2):Math.min(a.x,b.x)+w+1,a.y+(a.row!==b.row?3:1),a.row!==b.row?'▼':b.x>a.x?'▶':'◀','dim');}
      legs.forEach((leg,i)=>{
        const {x:bx,y:by}=at(i),st=String(leg.state||'');
        const mark=st==='done'?['✓','lvl_g']:st==='active'?['●','g_work']:st==='failed'||st==='dead'?['✕','g_dead']:['·','dim'];
        outline(bx,by,w,3,'dim');
        put(bx+w-1-3,by,' '+mark[0]+' ',mark[1]);
        put(bx+2,by,' '+cut(leg.name||'·',Math.max(0,w-9))+' ','loc_repo');
      });
      top+=(Math.floor((legs.length-1)/per)+1)*4;
    }
  }
  // The stage boxes (`_stage_grid`): a step each, at most six a row (a snake), in `stage_room` (the popup's columns less ten, from cell 4); fewer than
  // three steps stand at most 64 cells each. In the frame (`fit`) a box is as tall as its own value lines, a row as its tallest box, and a box's `by`
  // names the model and effort as Fleet does; before 11-27 every box is as tall as the tallest (4 to 10 rows), its values one cell short of the rail.
  let stageRoom=Math.max(1,columns-10),end=top;
  if(stages.length<3)stageRoom=Math.min(stageRoom,64*stages.length);
  if(stages.length){
    const per=Math.min(stages.length,Math.max(3,Math.min(6,Math.floor((stageRoom+GAP)/(36+GAP)))));
    const w=Math.floor((stageRoom-GAP*(per-1))/per),vroom=w-4-LW;
    const linesOf=s=>{
      const lines=[],h=clean(s.harness).trim(),todo=s.mark===''&&!s.current;
      if(h)lines.push(['by',[[h,'hb_'+h],...(s.model?[[' '+[clean(s.model),F?clean(s.effort):''].filter(Boolean).join(' '),'loc_repo']]:[])]]);
      lines.push(['time',[[clip(s.when||(F?'':s.elapsed)||'·',vroom),todo?'dim':'loc_repo']]]);
      if(s.note)lines.push(['rounds',[[clip(s.note,vroom),'dim']]]);
      // The panel's value for a stage's gate is `true` when it passed (`stage_doer`): a pass mark, not a gate in words; only a gate in words is a line.
      if(typeof s.gate==='string'&&s.gate.trim())lines.push(['gate',[[clip(s.gate,vroom-3),'dim'],...(s.mark==='✓'?[[' ✓','lvl_g']]:[])]]);
      lines.push(['out',[[clip(s.out||'·',vroom),'dim']]]);
      lines.push(['unit',[[clip(s.unit||'·',vroom),'dim']]]);
      if(s.says)lines.push(['says',[[clip(s.says,vroom),'dim']]]);
      return lines;
    };
    const bodies=stages.map(linesOf),tallest=Math.max(4,Math.min(10,Math.max(...bodies.map(l=>l.length))+2));
    const heights=bodies.map(l=>F?l.length+2:tallest);
    const rowHeights=[];for(let i=0;i<stages.length;i+=per)rowHeights.push(Math.max(...heights.slice(i,i+per)));
    const rowTops=[top];for(const h of rowHeights.slice(0,-1))rowTops.push(rowTops[rowTops.length-1]+h+1);
    const spots=stages.map((_,i)=>{const r=Math.floor(i/per),k=i%per,col=r%2===0?k:per-1-k;return {x:4+col*(w+GAP),y:rowTops[r],row:r};});
    // The arrows of a chain (each stage after the one before it): `▶`/`◀` between the boxes of a row (on a fitted box's third row, else its middle),
    // `▼` under the row's turn; drawn over the boxes in the frame (Fleet's order), under them before 11-27.
    const arrows=()=>{for(let i=0;i+1<stages.length;i++){
      const a=spots[i],b=spots[i+1];
      if(a.row!==b.row){const ay=a.y+rowHeights[a.row],ax=a.x+Math.floor(w/2);if(cellAt(ax,ay)===' '||cellAt(ax,ay)==='─')put(ax,ay,'▼','dim');continue;}
      put(Math.min(a.x,b.x)+w+1,a.y+(F?2:Math.floor(tallest/2)),b.x>a.x?'▶':'◀','dim');
    }};
    if(!F)arrows();
    stages.forEach((s,i)=>{
      const {x:bx,y:by}=spots[i],st=stat(s),h=heights[i];
      const verdict=clean(s.verdict).trim()||(F?{done:'done',active:'running',failed:'failed',todo:'pending'}[st]:clean(s.state).trim());
      const rightText=' '+MARK[st][0]+' '+(w<34||!verdict?'':verdict+' '),rw=size(rightText);
      // (the colors this first screen has drawn a box in: its edge the stage's while it runs, the end dim, the space and the mark in the mark's color)
      outline(bx,by,w,h,s.current?(s.key||'dim'):st==='failed'?'lvl_r':'dim');
      // (the name over the end in a narrow box before 11-27, under it in the frame, as Fleet's `_stage_box` writes it)
      const name=()=>put(bx+2,by,' '+clip(s.name||'·',w-6-rw)+' ',ink(s.key));
      if(F)name();
      put(bx+w-1-rw,by,rightText,'dim');
      put(bx+w-1-rw,by,' '+MARK[st][0],MARK[st][1]);
      if(!F)name();
      bodies[i].slice(0,h-2).forEach(([label,parts],k)=>{
        let px=put(bx+2,by+1+k,label.padEnd(LW),'dim',bx+w-1);if(!F)px=bx+2+LW;
        for(const [value,key] of parts)px=put(px,by+1+k,value,key,bx+w-(F?1:2));
      });
    });
    if(F)arrows();
    end=rowTops[rowTops.length-1]+rowHeights[rowHeights.length-1];
    // (stages beyond the sixteen the panel carries: `+N` under the boxes)
    const more=Math.trunc(Number(route.stage_more))||0;
    if(more>0)put(4,end,'+'+more,'dim'),end+=F?1:0;
  }
  if(F){
    // The frame to its content (`_route_frame_edges`, `_route_panel_edges(keep_content=True)`), closed under the last row of boxes.
    for(let xx=1;xx<right;xx++)put(xx,end,'═','dim');
    for(let yy=1;yy<end;yy++){put(0,yy,'║','dim');put(right,yy,'║','dim');}
    put(0,0,'╔','dim');put(right,0,'╗','dim');put(0,end,'╚','dim');put(right,end,'╝','dim');
    for(let yy=panelY+1;yy<end;yy++)for(const xx of [panelLeft,panelRight])if(cellAt(xx,yy)===' ')put(xx,yy,'│','dim');
    put(panelLeft,end,'╧','dim');put(panelRight,end,'╧','dim');
  }
  // Cells back to parts (equal keys join), the row's trailing blanks gone.
  const text=(value,key)=>({text:value,...(key?(styles[key]||{dim:key==='dim'}):{})});
  const rows=grid.map(cells=>{
    const out=[];let last=cells.length;
    while(last>0&&(!cells[last-1]||cells[last-1].c===' '))last--;
    for(let i=0;i<last;i++){
      const cell=cells[i]||{c:' ',key:null};
      const prev=out[out.length-1];
      if(prev&&prev.key===cell.key)prev.value+=cell.c;else out.push({key:cell.key,value:cell.c});
    }
    return out.map(p=>text(p.value,p.key));
  });
  while(rows.length&&!rows[rows.length-1].length)rows.pop();
  const routes=[];for(const r of list)if(!routes.includes(String(r.id)))routes.push(String(r.id));
  return {rows,hits:[],routes};
}
// The shape's own word before a stage line's position (`staged`, `map-reduce`; none for a route that names none), the word `staged` itself
// never written (11-19: the form `team` says it), and the test for a route that reads a stage line: one each, for `render`.
function stageWordOf(shape){return /^staged/.test(shape)?'staged':/^(|unknown|framed|one-shot-owner)$/.test(shape)?'':shape;}
function stageLeadOf(r){const word=stageWordOf(String((r&&r.shape)||''));return word==='staged'?'':word;}
function stageLinedOf(r){const shape=String((r&&r.shape)||''),n=Array.isArray(r&&r.stages)?r.stages.length:0;
  return shape!=='framed'&&(/^staged/.test(shape)?n>0:n>1);}
module.exports={render,tabs:TABS,keyRows,defaults,fields,fleetDefaults,change,appearance,groundTone,options:OPTIONS,SPIN,FACES,breathStep,popup,popupWidth,popupRoom,messagesEntries,memoryEntries,saidEntries,shellBody,scheduledBody,goalsBody,goalWorked,resultsBody,veil,
  RULE:{PEAK:RULE_PEAK,FADE:RULE_FADE,SCAN:RULE_SCAN,REST:RULE_REST,EASE:RULE_EASE},scanAt,WAVE:{COUNT:WAVE_COUNT,LAP:WAVE_LAP,STEPS:WAVE_STEPS,PEAK:WAVE_PEAK,FLOOR:WAVE_FLOOR,MIN:WAVE_MIN},
  BORDER:{LIT:BORDER_LIT,ARC:BORDER_ARC,LAP:BORDER_LAP,SHADES:BORDER_SHADES,BREATHE:BORDER_BREATHE,BREATHE_STEPS:BORDER_BREATHE_STEPS,BREATHE_STEPS_256:BORDER_BREATHE_STEPS_256}};
module.exports.routesBody=routesBody;
module.exports.routePageFirst=routePageFirst;
module.exports.routeFramed=routeFramed;
