"""12-16 (popup session ground): the popup's ground follows the ground of the window it is over.

Where that ground's color is known (the one a native painted itself: OpenCode's) the ground, line and chosen row are
taken from it part way toward the face's earth tones (`FACES.*.popupOn`); where only dark or light is known (Claude,
Codex) they are the face's fixed values. This runs the real popup paint with synthetic values: each face and color count, the contrast floors
on the grounds OpenCode's own themes paint, the face mismatch, mono / eight colors / NO_COLOR with no ground at all, the
settings popup, the same cells for every harness that gives no ground, and a design that keeps the terminal's own ground
(`popup` null) by values alone. The terminal's own cells under each harness are in `session_shell_popup.test.py`.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"

HEAD = r"""
const assert=require('node:assert/strict'),path=require('node:path');
const pv=require(path.join(process.argv[1],'panel-view.cjs')),settings=require(path.join(process.argv[1],'settings-popup.cjs'));
const styles={dim:{dim:true}};
const body=[[{text:'PLAIN '},{text:'DIMW',dim:true},{text:'ROSE',role:'accent'},{text:'REDW',foreground:217},{text:'YELW',foreground:186},
  {text:'GRNW',foreground:150},{text:'HCL',foreground:209},{text:'HCX',foreground:147},{text:'HOC',foreground:153},{text:'STW',foreground:219}],
 [{text:'PICK',foreground:253,bold:true,tint:true},{text:'ROSP',role:'accent',tint:true},{text:'DIMP',dim:true,tint:true},{text:'REDP',foreground:217,tint:true}]];
const draw=({colors=1<<24,background='dark',ground='',configuration={},noColor=false}={})=>pv.popup({cols:100,rows:30,kind:'text',
  title:[{text:'TITLE'}],body,sections:['QUESTIONS'],model:{styles,colors,no_color:noColor},configuration,background,ground});
const cells=r=>r.rows.flat();
const find=(r,t)=>cells(r).find(p=>p.text===t);
const rgb=v=>{if(typeof v==='string'){const m=/^#(..)(..)(..)$/.exec(v);return m.slice(1).map(x=>parseInt(x,16));}
  if(v>=232){const g=8+10*(v-232);return [g,g,g];}const n=v-16,s=[0,95,135,175,215,255];return [s[Math.floor(n/36)],s[Math.floor(n/6)%6],s[n%6]];};
const lum=c=>{const [r,g,b]=rgb(c).map(x=>{x/=255;return x<=0.04045?x/12.92:((x+0.055)/1.055)**2.4;});return 0.2126*r+0.7152*g+0.0722*b;};
const ratio=(a,b)=>{const x=lum(a),y=lum(b);return (Math.max(x,y)+0.05)/(Math.min(x,y)+0.05);};
"""


class PopupSessionGroundTest(unittest.TestCase):
    def node(self, script):
        result = subprocess.run(["node", "-e", HEAD + script, str(SHELL)], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_known_ground_is_taken_part_way_to_the_earth_tones_each_face_and_color_count(self):
        self.node(r"""
// ground -> [popup, line, chosen] in 24-bit color; the 256-color steps are the nearest ones.
const WANT={dark:{'#0a0a0a':['#1a1614','#65594e','#442e1b'],'#1e1e2e':['#242026','#6e625e','#4f392f']},
 light:{'#ffffff':['#f8f3ee','#a6917f','#ffe6d2'],'#fdf6e3':['#f7efe0','#a6907c','#fee1c4']}};
for(const [face,table] of Object.entries(WANT))for(const [ground,[popup,line,chosen]] of Object.entries(table))for(const colors of [1<<24,256]){
  const r=draw({colors,background:face,ground}),label=[face,ground,colors].join(' ');
  const want=colors>256?{popup,line,chosen}:{popup:find(r,'PLAIN ').background,line:null,chosen:find(r,'PICK').background};
  if(colors>256){assert.equal(find(r,'PLAIN ').background,popup,label);assert.equal(find(r,'PICK').background,chosen,label);
    assert(cells(r).filter(p=>p.text.startsWith('╭')).every(p=>p.foreground===line),label+' line');
    assert(cells(r).filter(p=>p.margin).every(p=>p.background===popup),label+' margin');}
  else{for(const p of cells(r))if(p.background!==undefined)assert(Number.isInteger(p.background),label+' a palette step');
    assert.notEqual(want.popup,want.chosen,label+' chosen against ground');}
}
""")

    def test_every_word_reads_on_a_ground_a_native_painted(self):
        self.node(r"""
const low=[];
for(const [face,grounds] of [['dark',['#0a0a0a','#1e1e2e','#1a1b26']],['light',['#ffffff','#fdf6e3','#e1e2e7']]])
for(const ground of grounds)for(const colors of [1<<24,256]){
  const r=draw({colors,background:face,ground}),label=[face,ground,colors].join(' ');
  // 3.3 on the ground, 2.9 on the chosen row on the dark face; the light face's harness orange and rose are the
  // palette's own deep steps, so 2.6 and 2.2 there (measured, not to be lowered by a new design).
  const floors=face==='dark'?[3.3,2.6]:[2.6,2.2];
  for(const p of cells(r)){if(!/^[A-Z]{3,}/.test(p.text))continue;
    const chosen=p.background===find(r,'PICK').background,k=ratio(p.foreground,p.background);
    if(k<floors[chosen?1:0])low.push([label,p.text,+k.toFixed(2)]);}
  assert(ratio(find(r,'TITLE').foreground,find(r,'PLAIN ').background)>=10,label+' title');
  assert(ratio(cells(r).find(p=>p.text.startsWith('╭')).foreground,find(r,'PLAIN ').background)>=2.4,label+' line');
}
assert.deepEqual(low,[],JSON.stringify(low));
""")

    def test_no_ground_and_a_mismatched_one_keep_the_faces_fixed_values(self):
        self.node(r"""
for(const colors of [256,1<<24])for(const background of ['','dark','light']){
  const plain=draw({colors,background});
  assert.deepEqual(draw({colors,background,ground:''}).rows,plain.rows);
  // A ground of the other lightness (a light theme setting over a dark painted ground, or the reverse) is not used.
  assert.deepEqual(draw({colors,background,ground:background==='light'?'#1e1e2e':'#fdf6e3'}).rows,plain.rows);
  // Claude and Codex give none: their popups are the same cells (the paint takes no harness at all).
  assert.equal(find(plain,'PLAIN ').background,background==='light'?(colors>256?'#f8f3ee':255):(colors>256?'#1f1b19':234));
}
assert.deepEqual(draw({configuration:{theme:'light'},background:'light',ground:'#1e1e2e'}).rows,draw({configuration:{theme:'light'},background:'light'}).rows);
""")

    def test_without_hue_there_is_no_ground_even_with_a_known_one(self):
        self.node(r"""
for(const o of [{colors:8},{noColor:true},{configuration:{theme:'mono'}},{colors:1<<24,noColor:true}]){
  const r=draw({ground:'#1e1e2e',...o}),label=JSON.stringify(o);
  assert(cells(r).every(p=>p.background===undefined&&p.margin===undefined),label+' a ground');
  assert(cells(r).filter(p=>p.text==='PICK').every(p=>p.reverse===true),label+' not reversed');
}
""")

    def test_the_settings_popup_takes_the_ground_too(self):
        self.node(r"""
const made=settings.create({},{});
const view=ground=>settings.draw({width:100,height:30,settings:made,model:{colors:1<<24},configuration:{},background:'dark',ground});
const grounds=r=>[...new Set(cells(r).map(p=>p.background).filter(Boolean))].sort();
assert.deepEqual(grounds(view('')),['#1f1b19','#42322a']);
assert.deepEqual(grounds(view('#1e1e2e')),['#242026','#4f392f']);
// The panel's own drawing hands it on.
const whole=pv.render({width:100,height:30,settings:made,model:{colors:1<<24},configuration:{},background:'dark',ground:'#1e1e2e'});
assert.deepEqual(grounds(whole),['#242026','#4f392f']);
""")

    def test_another_design_is_a_change_of_values_alone(self):
        self.node(r"""
// The terminal's own ground (`popup` null): no ground painted for Claude and Codex, the painted one kept as it is.
Object.assign(pv.FACES.dark,{popup:null,rgb:{...pv.FACES.dark.rgb,popup:null},popupOn:{popup:['#000000',0],popupLine:['#ffffff',0.48],chosen:['#6d86c8',0.35]}});
for(const colors of [256,1<<24]){const r=draw({colors});assert.equal(find(r,'PLAIN ').background,null);
  assert(find(r,'PICK').background!==null);}
assert.equal(find(draw({ground:'#1e1e2e'}),'PLAIN ').background,'#1e1e2e');
""")


if __name__ == "__main__":
    unittest.main()
