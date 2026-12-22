"""12-22 (the person: "NOW와 작업|소통|기록 쪽에 한칸 간격 두고"): one empty row between the panel's head and its tab row.

1. where the row stands, the panel is the one a row lower without it, with that one empty row over the tab row: no other row is lost,
   moved or drawn differently, and presses below it move with their rows;
2. where it does not stand (a low window, or one whose tab row would lose its rule for it) the panel is the one without it;
3. it stands or not alike in the three tabs, so a press on a tab moves nothing of the frame; at 40 rows with a few routes it stands;
4. the panel is drawn once for a screen drawn before and at most three times for a new one (itself, and each other tab asked once for both
   layouts), in the heights where that row gives way too;
5. the forms without tabs (the bottom layout, the folded strip) have no such row.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import subprocess
import unittest
from pathlib import Path

RENDERER = Path(__file__).resolve().parents[1] / "utilities/session-shell/panel-view.cjs"

SCRIPT = r"""
const assert=require('node:assert/strict'),pv=require(process.argv[1]),P=text=>({text}),TABS=['work','requests','records'];
const route=i=>({id:'r'+i,title:'Route '+i,state:'working',kind:'working',kind_word:'code',elapsed:'12m',paint:{glyph:P('⠏'),harness:P('claude'),ctx:P('31%')}});
const model=n=>({tag:'[e9]',repo:[P('hearting')],selected:[P('Opus high')],session_title:'Tab gap',now:'Setting the head apart',
  routes:Array.from({length:n},(_,i)=>route(i)),route_count:n,route_total:n,
  messages:[1,2,3,4,5].map(at=>({way:'←',who:'[b2]',text:'message '+at,at})),
  memory_items:[1,2,3].map(i=>({tier:'durable',kind:'decision',age:'10m',text:'record '+i})),quota:[P('5h 18%'),P(' │ '),P('7d 64%')]});
const draw=(n,width,height,tab,tabGap,more={})=>pv.render({width,height,side:true,fill:true,sid:'s',harness:'claude',tab,tabGap,configuration:{},
  model:model(n),state:'idle',frame:1,background:'dark',brief:()=>null,sent:()=>[],...more});
const text=r=>r.map(p=>p.text).join(''),tabRow=v=>v.rows.findIndex(r=>/작업.*│ 소통/.test(text(r))),empty=r=>/^│ +│$/.test(text(r));
const rule=v=>/━/.test(text(v.rows[tabRow(v)+1]));
let stood=0;
// (how often one draw alone asks for the questions: the bottom layout asks no other tab)
let per=0;pv.render({width:100,height:16,side:false,fill:true,sid:'s',harness:'claude',configuration:{},model:model(2),state:'idle',frame:1,background:'dark',brief:()=>{per++;return null;},sent:()=>[]});
for(const n of [0,4,8])for(const width of [40,54])for(let height=8;height<=60;height+=n===8?1:3){
  const seen=TABS.map(tab=>{
    const where=[n,width,height,tab].join(' '),v=draw(n,width,height,tab),bare=draw(n,width,height,tab,false),at=tabRow(v);
    assert(at>0,where);
    if(!empty(v.rows[at-1])){assert.deepEqual([v.rows,v.hits],[bare.rows,bare.hits],where);return at+' none';}
    const lower=draw(n,width,height-1,tab,false),rows=v.rows.slice();rows.splice(at-1,1);
    assert.deepEqual(rows,lower.rows,where);
    assert(rule(v),where+' the tab row keeps its rule');
    assert(!v.hits.some(h=>h.row===at-1),where+' the empty row takes no press');
    assert.deepEqual(v.hits.map(h=>({...h,row:h.row>=at?h.row-1:h.row})),lower.hits,where);
    stood++;return at+' gap';
  });
  assert.equal(new Set(seen).size,1,[n,width,height,...seen].join(' '));
  if(n<8&&height>=40)assert(seen[0].endsWith('gap'),[n,width,height].join(' '));
}
assert(stood>100,String(stood));
// Each draw of a panel, the other tabs' included, asks for the questions: counted by it. A first draw asks the two other tabs once, and once more
// only where the empty row would cost the tab row its rule; the same screen drawn again asks none.
let twice=0,first3=0;
for(const n of [4,8])for(let height=16;height<=60;height++)for(const tab of TABS){
  let calls=0;const m=model(n);
  const args={width:40,height,side:true,fill:true,sid:'s',harness:'claude',tab,configuration:{},model:m,state:'idle',frame:1,background:'dark',brief:()=>{calls++;return null;},sent:()=>[]};
  const first=pv.render(args),asked=calls;calls=0;const again=pv.render({...args,frame:9});
  assert(asked>=1&&asked<=5*per,[n,height,tab,asked].join(' '));asked>3*per?twice++:first3++;assert.equal(calls,per,[n,height,tab,'again',calls].join(' '));
  assert.deepEqual(again.hits,first.hits);
}
assert(first3>4*twice,first3+' '+twice);
for(const more of [{side:false,width:100,height:16},{folded:true}]){
  const a=draw(2,54,30,'work',true,more),b=draw(2,54,30,'work',false,more);assert.deepEqual([a.rows,a.hits],[b.rows,b.hits]);}
"""


class TabGap(unittest.TestCase):
    def test_one_empty_row_parts_the_head_from_the_tab_row(self):
        result = subprocess.run(["node", "-e", SCRIPT, str(RENDERER)], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[:3000])


if __name__ == "__main__":
    unittest.main()
