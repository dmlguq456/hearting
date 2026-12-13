"""12-02 (the person: "그 질문 창에서 답변을 쓸떄 마지막 선지를 고른것 같은 오해가 있는듯 한데.." / "그것도 고쳐줘"):
writing an answer never shows or sends a choice the person did not pick.

A question with three choices (one recommended) and an answer row. Before the fix, ↓ down to the answer row went
through the last choice: the arrow's mark stayed on it while writing (`▶` and the chosen ground) and Enter sent it
with the text; a click on the row kept the recommended choice marked; ↑ from the text back to the choices marked
none, and ↓ from there marked the first choice and sent it with the text; the summary row shown while the send
waits left the text out.
Each scene runs the real editor with synthetic values, now and on the editor before the fix (main at 5ee3fbec2):
a fixed scene must fail there, a kept one must pass there too.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
BEFORE = "5ee3fbec2"

PRELUDE = r"""
const assert=require('node:assert/strict'),Module=require('node:module'),fs=require('node:fs'),dir=process.argv[1];
const previous=new Module(dir+'/block-input.cjs');previous.filename=dir+'/block-input.cjs';previous.paths=module.paths;
previous._compile(fs.readFileSync(0,'utf8'),previous.filename);
const editors={now:require(dir+'/block-input.cjs'),before:previous.exports};
const measure=s=>[...s].reduce((n,c)=>n+(/\p{Mark}/u.test(c)?0:c.codePointAt(0)>=0x2e80?2:1),0);
function setup(create,extra={},hold=false){let sent,release;
 const b=create({cellWidth:measure,changed(){},action(){},answer:x=>(sent=x,hold?new Promise(r=>release=r):Promise.resolve({state:'submitted'}))});
 const q={id:'q',question:'Synthetic question',recommended:1,free_text:true,choices:[1,2,3].map(n=>({value:'v'+n,label:'Item '+n})),...extra};
 b.update([{id:'synthetic',revision:'one',answerable:true,questions:[q]}],'',{});b.enter();
 return {b,get sent(){return sent},release:()=>release({state:'submitted'})};}
const rows=b=>b.detail({columns:72,budget:20});
// The choices carrying the mark `▶`, and the choices on the chosen ground, by number.
const marked=b=>rows(b).filter(r=>r.some(p=>p.role==='choice-mark')).map(r=>r.find(p=>Number.isInteger(p.choiceIndex)).choiceIndex+1);
const ground=b=>rows(b).filter(r=>r.some(p=>Number.isInteger(p.choiceIndex))&&r.some(p=>p.tint)).map(r=>r.find(p=>Number.isInteger(p.choiceIndex)).choiceIndex+1);
const words=b=>rows(b).map(r=>r.map(p=>p.text).join('')).join('\n');
const KEY={down:'\x1b[B',up:'\x1b[A'};
function step(x,k){if(k==='click-write')x.b.write();else if(/^click-\d$/.test(k))x.b.choose(Number(k.slice(6))-1);else x.b.input(Buffer.from(KEY[k]??k));}
async function enter(x){x.b.input(Buffer.from('\r'));await new Promise(r=>setImmediate(r));return x.sent?.answers?.q??null;}
// Runs a scene on both editors: `fixed` must fail before the fix, a kept scene must pass on both.
async function scene(name,fixed,check){
 await check(editors.now);let before='PASS';try{await check(editors.before);}catch{before='FAIL';}
 if(fixed)assert.equal(before,'FAIL',name+' must fail on the editor before the fix');else assert.equal(before,'PASS',name+' is kept as it was');
 console.log('SCENE '+name+' now=PASS before='+before);
}
"""

# The paths of the report: 가 type at once, 나 ↓ to the end then type, 라 a click on the answer row then type
# (with the recommended choice in the middle, and last, where ↓ reaches the row from the default mark at once).
WRITING = r"""
const paths=[['가',[]],['나',['down','down']],['라',['click-write']]];
"""


class QuestionWriteChoiceTest(unittest.TestCase):
    def node(self, body):
        before = subprocess.check_output(["git", "show", f"{BEFORE}:utilities/session-shell/block-input.cjs"],
                                         cwd=ROOT, text=True, timeout=10)
        result = subprocess.run(["node", "-e", PRELUDE + WRITING + "\n(async()=>{" + body + "})().catch(e=>{console.error(e);process.exit(1)});",
                                 str(SHELL)], input=before, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        print(result.stdout, flush=True)
        return result.stdout

    def test_1_writing_marks_no_choice_the_person_did_not_pick(self):
        out = self.node(r"""
  await scene('1-no-mark-while-writing',true,async create=>{
   for(const recommended of [1,2])for(const [path,keys] of paths){const x=setup(create,{recommended}),tag=path+' recommended '+recommended;
    for(const k of keys)step(x,k);
    if(keys.length){assert(x.b.typing,tag+' in the answer row');assert.deepEqual(marked(x.b),[],tag+' entered\n'+words(x.b));assert.deepEqual(ground(x.b),[],tag+' entered ground');}
    step(x,'가나');assert.deepEqual(marked(x.b),[],tag+' writing\n'+words(x.b));assert.deepEqual(ground(x.b),[],tag+' writing ground');
    assert(words(x.b).includes('› 가나'),tag+' the text stands');}
  });
""")
        self.assertIn("SCENE 1-no-mark-while-writing now=PASS before=FAIL", out)

    def test_2_a_written_answer_sends_only_the_text(self):
        out = self.node(r"""
  await scene('2-text-only',true,async create=>{
   for(const recommended of [1,2])for(const [path,keys] of paths){const tag=path+' recommended '+recommended;
    const x=setup(create,{recommended});for(const k of keys)step(x,k);step(x,'가나');
    assert.deepEqual(await enter(x),['가나'],tag);
    // Entered with nothing written, Enter sends no choice: `empty answer` keeps the question open.
    if(keys.length){const y=setup(create,{recommended});for(const k of keys)step(y,k);assert.equal(await enter(y),null,tag+' empty');
     assert(words(y.b).includes('empty answer'),tag+' empty word');}}
  });
""")
        self.assertIn("SCENE 2-text-only now=PASS before=FAIL", out)

    def test_3_a_choice_the_person_picked_stays_beside_the_text(self):
        # The spec's `[choice value, text]`: picked by ↓, its number or a click, then written; or picked by its
        # number on the last choice, then ↓ into the row (its number stays) — unchanged.
        out = self.node(r"""
  await scene('3-picked-and-text-kept',false,async create=>{
   for(const [keys,mark,sent] of [[['down'],[3],['v3','가나']],[['1'],[1],['v1','가나']],[['click-1'],[1],['v1','가나']],
     [['3','down'],[3],['v3','가나']],[['click-3','click-write'],[3],['v3','가나']]]){const x=setup(create),tag=JSON.stringify(keys);
    for(const k of keys)step(x,k);step(x,'가나');
    assert.deepEqual(marked(x.b),mark,tag+'\n'+words(x.b));assert.deepEqual(ground(x.b),mark,tag+' ground');assert(words(x.b).includes('› 가나'),tag);
    assert.deepEqual(await enter(x),sent,tag);}
  });
""")
        self.assertIn("SCENE 3-picked-and-text-kept now=PASS before=PASS", out)

    def test_4_up_returns_to_the_choices_and_down_writes_again(self):
        # ↑ from the text picks nothing (Enter then sends the text alone, as before); a choice still marked stands
        # there at once, else the next ↑ marks the last choice; ↓ from there writes again with no mark (scene 1).
        out = self.node(r"""
  await scene('4-up-and-back',true,async create=>{
   for(const [path,keys] of [['가',[]],['나',['down','down']]]){const tag=path;
    const x=setup(create);for(const k of keys)step(x,k);step(x,'가나');
    step(x,'up');assert(!x.b.typing,tag+' back on the choices');assert.deepEqual(marked(x.b),[],tag+' ↑ picks nothing\n'+words(x.b));
    assert(words(x.b).includes('› 가나'),tag+' the text stays');
    step(x,'down');assert(x.b.typing,tag+' ↓ writes again');assert.deepEqual(marked(x.b),[],tag+' writing again\n'+words(x.b));
    step(x,'다');assert.deepEqual(await enter(x),['가나다'],tag);
    const y=setup(create);for(const k of keys)step(y,k);step(y,'가나');step(y,'up');assert.deepEqual(await enter(y),['가나'],tag+' Enter after ↑');
    const z=setup(create);for(const k of keys)step(z,k);step(z,'가나');step(z,'up');step(z,'up');
    assert.deepEqual(marked(z.b),[3],tag+' the next ↑ marks the last choice\n'+words(z.b));
    step(z,'down');assert(z.b.typing,tag);assert.deepEqual(marked(z.b),[],tag+' ↓ writes again, the mark off');
    step(z,'다');assert.deepEqual(await enter(z),['가나다'],tag);}
   // A choice picked before writing is marked as ↑ comes back.
   const w=setup(create);for(const k of ['1','가나','up'])step(w,k);assert.deepEqual(marked(w.b),[1]);assert.deepEqual(await enter(w),['v1','가나']);
  });
""")
        self.assertIn("SCENE 4-up-and-back now=PASS before=FAIL", out)

    def test_5_the_summary_rows_read_the_sent_values(self):
        out = self.node(r"""
  await scene('5-summary-is-sent',true,async create=>{
   for(const [keys,sent,summary,panel] of [[['가나'],['가나'],'▶ 가나','가나 (Synthetic…)'],[['down','down','가나'],['가나'],'▶ 가나','가나 (Synthetic…)'],
     [['click-write','가나'],['가나'],'▶ 가나','가나 (Synthetic…)'],[['1','가나'],['v1','가나'],'▶ 1 · v1, 가나','Item 1 (Synthetic…), 가나 (Synthetic…)'],
     [['down','가나'],['v3','가나'],'▶ 3 · v3, 가나','Item 3 (Synthetic…), 가나 (Synthetic…)']]){const x=setup(create,{},true),tag=JSON.stringify(keys);
    for(const k of keys)step(x,k);x.b.input(Buffer.from('\r'));
    // While the send waits for its receipt the question box shows the answer's summary row.
    const shown=rows(x.b).map(r=>r.map(p=>p.text).join('')).filter(t=>t.startsWith('▶ ')&&!t.startsWith('▶ ◑'));
    assert.deepEqual(shown,[summary],tag+' summary\n'+words(x.b));
    x.release();await new Promise(r=>setImmediate(r));assert.deepEqual(x.sent.answers.q,sent,tag+' sent');
    const line=x.b.sent()[0].map(p=>p.text).join('');assert.equal(line,'✓ answer sent · '+panel,tag+' panel');
    x.b.enter(x.b.sent()[0].open);assert(words(x.b).includes('✓ answer sent · '+panel),tag+' its question read again');}
  });
""")
        self.assertIn("SCENE 5-summary-is-sent now=PASS before=FAIL", out)


if __name__ == "__main__":
    unittest.main()
