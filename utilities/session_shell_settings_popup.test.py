"""The panel gear is the same modal editor on every side of a session."""
import os
import sys
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from contextlib import contextmanager
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools"), str(ROOT / "tools/install")]
import session_shell as shell
import fixture_env
import opencode_enabled_fixture
from fleet.explorer import focus, model_catalog


def shared_tier_codex_table():
    """The shipped Codex table with `deep` and `balanced-deep` sharing `tier/deep`;
    the shipped profiles name their models, so no tier row has two consumers."""
    text = (ROOT / "adapters/codex/config/models.conf").read_text(encoding="utf-8")
    for key, spec in (("CFG_MODEL_PROFILE_DEEP", "deep:xhigh"), ("CFG_MODEL_PROFILE_BALANCED_DEEP", "deep:medium")):
        text, count = re.subn(rf"(?m)^{key}=.*$", f"{key}={spec}", text)
        assert count == 1, key
    return text


class SettingsPopupTest(unittest.TestCase):
    def popup_payload(self, before, edit):
        # Exercise the actual popup through its write boundary, without starting a host.
        script = """
const ui=require(process.argv[1]),s=ui.create(JSON.parse(process.argv[2]));
const key=k=>ui.key(s,k);
""" + edit + """
ui.save(s,async(op,payload)=>{console.log(JSON.stringify(payload));return {ok:false};});
"""
        result = subprocess.run(["node", "-e", script, str(ROOT / "utilities/session-shell/settings-popup.cjs"),
                                 json.dumps(before)], check=True, capture_output=True, text=True)
        return json.loads(result.stdout)

    def test_width_save_preserves_a_newer_theme_in_another_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_CONFIG_HOME": tmp}
            path = shell.policy_path(env)
            path.parent.mkdir()
            path.write_text('{"enabled":true, "theme":"terminal", "side_width":40}')
            path.chmod(0o600)
            opening = shell.display_policy(env)
            payload = self.popup_payload(opening, "s.page='placement';s.index=2;key('+');")
            shell.save_display_policy({**opening, "theme": "light", "position": "left"}, env)
            latest = path.read_bytes()
            written = shell.save_display_policy(payload, env)
            self.assertEqual((written["side_width"], written["theme"], written["position"]), (41, "light", "left"))
            self.assertEqual(written, shell.display_policy(env))
            self.assertEqual(payload, {"side_width": 41})
            self.assertIn(latest, [backup.read_bytes() for backup in path.parent.glob("*.backup-*")])

    @contextmanager
    def shared_tier(self, cells=({"harness": "codex", "cells": [
            {"target": "tier/deep", "model": "original", "state": "follow", "followable": True}]},)):
        """``cells=None``: the states as the product reads them from the table, no model list being there."""
        import model_config
        lists = {} if cells else {h: model_catalog.ModelCatalog(h, state="unavailable", source="fixture", observed_at=1)
                                  for h in shell.HARNESSES}
        with tempfile.TemporaryDirectory() as tmp, fixture_env.patched_environment(Path(tmp), ROOT), \
             mock.patch.object(model_catalog, "read_catalogs", return_value=lists), \
             mock.patch.object(focus, "_read_follow", **({"return_value": list(cells)} if cells else {"side_effect": focus._read_follow})):
            path = model_config.user_path("codex")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(shared_tier_codex_table(), encoding="utf-8")
            yield path

    def test_shared_tier_keep_moves_only_to_the_edited_profile(self):
        import model_follow_mark
        with self.shared_tier() as path:
            original = path.read_bytes()
            view = shell.panel_model_settings()["models"]["codex"]
            self.assertEqual(view["follow"]["tier/deep"]["profile"], "deep")
            chosen = next(name for name, _ in view["choices"] if name != view["profiles"]["deep"][0])
            payload = self.popup_payload(shell.DISPLAY_DEFAULTS, """
ui.loaded(s,'models',{ok:true,models:{codex:""" + json.dumps(view) + """}});
s.page='codex';
s.index=ui.items(s).findIndex(r=>r.target==='tier/deep');key('+');
s.index=ui.items(s).findIndex(r=>r.profile&&r.name==='deep');key('\\r');
s.index=ui.items(s).findIndex(r=>r.name===""" + json.dumps(chosen) + """);key('\\r');
s.index=ui.items(s).findIndex(r=>r.name==='high');key('\\r');
""")
            self.assertEqual(len(payload), 2)
            answer = shell.panel_model_settings(payload)
            self.assertTrue(answer["ok"], answer)
            marks = model_follow_mark.read_marks(path.read_text())
            self.assertNotIn("CFG_TIER_DEEP_MODEL", marks)
            self.assertEqual(marks["CFG_MODEL_PROFILE_DEEP"]["kind"], "keep")
            self.assertEqual(answer["models"]["codex"]["follow"]["tier/deep"]["profile"], "balanced-deep")
            saved = focus.read_model_config(refresh=False)
            self.assertEqual(saved["profile_map"]["codex"]["deep"], [chosen, "high"])
            self.assertEqual(saved["profile_target"]["codex"]["balanced-deep"], "tier/deep")
            self.assertEqual(saved["profile_map"]["codex"]["balanced-deep"], view["profiles"]["balanced-deep"])
            self.assertEqual([p.read_bytes() for p in path.parent.glob("models.conf.bak*")], [original])

    def test_the_second_profile_of_a_shared_line_takes_its_own_state_with_its_model(self):
        """The state a row shows is the one saved for it, whichever of the line's profiles it is: a model and a state chosen on
        `balanced-deep` were saved as `deep`'s state."""
        import model_follow_mark
        pick = """
const on=name=>{s.index=ui.items(s).findIndex(r=>r.profile&&r.name===name);};
const row=name=>ui.items(s).find(r=>r.profile&&r.name===name),state=name=>s.value[row(name).follow];
const model=(name,id)=>{on(name);key('\\r');s.index=ui.items(s).findIndex(r=>r.name===id);key('\\r');
  s.index=ui.items(s).findIndex(r=>r.name==='high');key('\\r');};
const back=name=>{const [id,effort]=s.base['codex/profile/'+name];on(name);key('\\r');s.index=ui.items(s).findIndex(r=>r.name===id);
  key('\\r');s.index=ui.items(s).findIndex(r=>r.name===effort);key('\\r');};
const said=(...want)=>{const got=['deep','balanced-deep'].map(state);if(String(got)!==String(want))throw new Error(got+' for '+want);};
"""
        for edit, shown, kept, items in (
                # its model, then its state: the shared line stays as it was
                ("model('balanced-deep',MODEL);said('follow','follow');on('balanced-deep');key('+');", ("follow", "keep"),
                 {"CFG_MODEL_PROFILE_BALANCED_DEEP"}, 2),
                # its state first, which both rows show, then its model: the state goes with the row it was set on
                ("on('balanced-deep');key('+');said('keep','keep');model('balanced-deep',MODEL);", ("follow", "keep"),
                 {"CFG_MODEL_PROFILE_BALANCED_DEEP"}, 2),
                # a state set on the other row stays there too: no row changes what it says when a model is picked
                ("on('deep');key('+');model('balanced-deep',MODEL);", ("keep", "keep"),
                 {"CFG_TIER_DEEP_MODEL", "CFG_MODEL_PROFILE_BALANCED_DEEP"}, 3),
                # both leave the line, one with a state of its own
                ("model('deep',MODEL);model('balanced-deep',MODEL);on('deep');key('+');", ("keep", "follow"),
                 {"CFG_MODEL_PROFILE_DEEP"}, 3),
                # back at its old model a row reads the shared line again
                ("model('balanced-deep',MODEL);on('balanced-deep');key('+');back('balanced-deep');said('follow','follow');"
                 "on('deep');key('+');", ("keep", "keep"), {"CFG_TIER_DEEP_MODEL"}, 1)):
            with self.subTest(edit=edit), self.shared_tier(cells=None) as path:
                view = shell.panel_model_settings()["models"]["codex"]
                self.assertEqual(view["follow"]["tier/deep"]["profiles"], ["deep", "balanced-deep"])
                chosen = next(name for name, _ in view["choices"] if name != view["profiles"]["deep"][0])
                payload = self.popup_payload(shell.DISPLAY_DEFAULTS, "ui.loaded(s,'models',{ok:true,models:{codex:"
                                             + json.dumps(view) + "}});s.page='codex';" + pick
                                             + edit.replace("MODEL", json.dumps(chosen)) + "said(%s,%s);" % tuple(map(json.dumps, shown)))
                self.assertEqual(len(payload), items, payload)
                answer = shell.panel_model_settings(payload)
                self.assertTrue(answer["ok"], answer)
                marks = model_follow_mark.read_marks(path.read_text())
                self.assertEqual({key for key, mark in marks.items() if mark["kind"] == "keep"}, kept)
                after = shell.panel_model_settings()["models"]["codex"]
                states = {name: cell["state"] for cell in after["follow"].values() for name in cell["profiles"]}
                self.assertEqual((states["deep"], states["balanced-deep"]), shown)
                self.assertEqual({name: after["profiles"][name] == [chosen, "high"] for name in ("deep", "balanced-deep")},
                                 {name: "model(%r" % name in edit and "back(" not in edit for name in ("deep", "balanced-deep")})

    def test_a_state_can_be_kept_while_no_model_list_is_read(self):
        """The window offers every state it shows: `follow` beside a model no list tells of was refused on save."""
        import model_follow_mark
        with self.shared_tier() as path:
            cells = [{"harness": "codex", "cells": [
                {"target": "tier/deep", "model": "original", "state": "follow", "why": "no-catalog", "followable": None}]}]
            with mock.patch.object(focus, "_read_follow", return_value=cells):
                self.assertEqual(shell.panel_model_settings()["models"]["codex"]["follow"]["tier/deep"]["state"], "follow")
                answer = shell.panel_model_settings([["codex", "follow", "tier/deep", "keep", "deep"]])
            self.assertEqual((answer["ok"], answer["saved"]), (True, [0]))
            self.assertEqual(model_follow_mark.read_marks(path.read_text())["CFG_TIER_DEEP_MODEL"]["kind"], "keep")

    def test_a_narrow_window_says_the_state_it_has_no_column_for(self):
        """At 32 cells the arrows still set the state: what they set is first under the rows, the model to put back in its row."""
        view = {"codex": {"profiles": {"deep": ["gpt-6.2-sol", "max"], "light": ["gpt-6-luna", "low"]}, "choices": [], "clearable": [],
                          "context": 600000, "windows": [], "newest": {}, "aliases": {},
                          "follow": {"profile/deep": {"profile": "deep", "profiles": ["deep"], "state": "follow", "undo": "gpt-6.1-sol@max"}}}}
        script = r"""
const assert=require('node:assert/strict'),dir=process.argv[1],v=require(dir+'/panel-view.cjs'),ui=require(dir+'/settings-popup.cjs');
for(const language of ['ko','en'])for(const side of [true,false]){
 const labels=Object.fromEntries(Object.entries(require(dir+'/../../tools/i18n/messages.json').messages)
  .filter(([k])=>k.startsWith('fleet.session_panel.')).map(([k,x])=>[k.split('.').pop(),x[language]]));
 const s=ui.create({...v.defaults},labels);ui.loaded(s,'models',{ok:true,models:JSON.parse(process.argv[2])});
 s.page='codex';s.index=ui.items(s).findIndex(r=>r.name==='deep');
 const drawn=()=>v.render({settings:s,width:32,height:34,side,model:{labels}}).rows.map(r=>r.map(p=>p.text).join(''));
 const has=(...words)=>{const lines=drawn();for(const w of words)assert(lines.some(x=>x.includes(w)),w+'\n'+lines.join('\n'));};
 const states=['follow','restore','keep'].map(w=>labels['gear_follow_'+w]);
 has('▶  deep  gpt-6.2-sol@max','│ '+states[0]+' · ');
 ui.key(s,'\x1b[C');assert.equal(s.value['codex/follow/profile/deep'],'gpt-6.1-sol@max');
 has('▶* deep  gpt-6.1-sol@max','│ → '+states[1]+' gpt-6.1');
 ui.key(s,'\x1b[C');assert.equal(s.value['codex/follow/profile/deep'],'keep');
 has('▶* deep  gpt-6.2-sol@max','│ → '+states[2]);
}
"""
        done = subprocess.run(["node", "-e", script, str(ROOT / "utilities/session-shell"), json.dumps(view)],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_each_profile_says_beside_its_model_what_a_newer_version_does(self):
        """12-30: one row for a profile. A name for the newest model of its family has nothing to follow or keep; the profiles
        that read one shared line show its one state, and `←→` on either changes it."""
        catalogs = {"claude": model_catalog.ModelCatalog(
            "claude", models=("opus", "sonnet", "claude-opus-9-9", "claude-sonnet-9-9"), state="available", source="fixture",
            observed_at=1, aliases={"opus": "claude-opus-9-9", "sonnet": "claude-sonnet-9-9"})}
        with self.shared_tier(), mock.patch.object(model_catalog, "read_catalogs", return_value=catalogs):
            table = shell.panel_model_settings()["models"]
        claude = {name: pair[0] for name, pair in table["claude"]["profiles"].items() if pair}
        self.assertEqual(table["claude"]["newest"], {name: "claude-%s-9-9" % model for name, model in claude.items()
                                                     if model in ("opus", "sonnet")})
        self.assertIn("deep", table["claude"]["newest"])
        self.assertEqual(table["codex"]["newest"], {})
        self.assertEqual(table["codex"]["follow"]["tier/deep"]["profiles"], ["deep", "balanced-deep"])
        script = r"""
const assert=require('node:assert/strict'),dir=process.argv[1],v=require(dir+'/panel-view.cjs'),ui=require(dir+'/settings-popup.cjs');
const labels=Object.fromEntries(Object.entries(require(dir+'/../../tools/i18n/messages.json').messages)
 .filter(([k])=>k.startsWith('fleet.session_panel.')).map(([k,x])=>[k.split('.').pop(),x.ko]));
const s=ui.create({...v.defaults},labels),enter='\r',esc='\x1b',right='\x1b[C',up='\x1b[A';
ui.loaded(s,'models',{ok:true,models:JSON.parse(process.argv[2])});
const drawn=(width=120)=>v.render({settings:s,width,height:34,side:true,model:{labels}}).rows.map(r=>r.map(p=>p.text).join(''));
const row=(name,width)=>drawn(width).find(x=>new RegExp('│ ... ?'+name+' ').test(x))||'';
const to=(page,name)=>{s.page=page;s.index=ui.items(s).findIndex(r=>r.profile&&r.name===name);assert(s.index>=0,name);};
to('claude','deep');
assert.match(row('deep'),/ opus@\w+ +늘 최신 +│/);assert(!row('deep').includes('‹'),row('deep'));
assert(drawn().some(x=>x.includes('프로필 ─')&&x.includes('새 판이 나오면')),drawn().join('\n'));
ui.key(s,right);assert.deepEqual(ui.edits(s),[],'nothing to set beside a name for the newest');
// Its own list has the name it holds, first, with the model it is now; the versions stand apart under it.
ui.key(s,enter);
const list=drawn(),at=w=>list.findIndex(x=>x.includes(w));
assert(at('늘 최신 ─')<at('지금 claude-opus-9-9')&&at('지금 claude-opus-9-9')<at('판을 정해 두기 ─'),list.join('\n'));
assert.match(list[at('지금 claude-opus-9-9')],/ opus +지금 claude-opus-9-9 +✓ /);
assert.deepEqual(ui.items(s).map(r=>[r.name,r.group]),[['opus','newest'],['sonnet','newest'],['claude-opus-9-9','pinned'],['claude-sonnet-9-9','pinned']]);
// A version chosen in its place is not called the newest, before it is saved either; the name chosen again is.
const pick=name=>{s.index=ui.items(s).findIndex(r=>r.name===name);ui.key(s,enter);ui.key(s,enter);};
pick('claude-opus-9-9');assert(row('deep').includes('claude-opus-9-9')&&!row('deep').includes('늘 최신'),row('deep'));
ui.key(s,enter);pick('sonnet');assert.match(row('deep'),/ sonnet@\w+ +늘 최신 +│/);
ui.key(s,enter);pick('opus');
// Two profiles on one line: one state, set from either row.
to('codex','balanced-deep');
for(const name of ['deep','balanced-deep'])assert.match(row(name),/‹ 따라감 +›/);
ui.key(s,right);
for(const name of ['deep','balanced-deep'])assert.match(row(name),/‹ 그대로 +›/);
assert.deepEqual(ui.edits(s),['codex/follow/tier/deep']);
assert.equal(drawn().filter(x=>x.includes('Codex deep · balanced-deep · 새 판이 나오면   따라감 → 그대로')).length,1,drawn().join('\\n'));
// The column stands only where every profile's name is whole beside it, in both languages.
for(const language of ['ko','en']){
 Object.assign(labels,Object.fromEntries(Object.entries(require(dir+'/../../tools/i18n/messages.json').messages)
  .filter(([k])=>k.startsWith('fleet.session_panel.')).map(([k,x])=>[k.split('.').pop(),x[language]])));
 for(let width=32;width<=120;width+=4){
  const lines=drawn(width),all=lines.join('\\n'),column=lines.some(x=>x.includes(labels.gear_profiles)&&x.includes(labels.gear_follow));
  for(const line of lines)assert([...line].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0)<=width,line);
  assert.equal(lines.filter(x=>x.includes('‹ '+labels.gear_follow_keep)).length,column?2:0,width+all);
  if(column)for(const name of ['deep','balanced-deep','balanced'])assert(lines.some(x=>x.includes(' '+name+' ')),width+all);
  assert(width<48||column,width+all);
 }
}
"""
        done = subprocess.run(["node", "-e", script, str(ROOT / "utilities/session-shell"), json.dumps(table)],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_model_only_keeps_the_shared_tiers_update_preference(self):
        import model_config
        import model_settings
        catalogs = {h: model_catalog.ModelCatalog(h, state="unavailable", source="fixture", observed_at=1)
                    for h in shell.HARNESSES}
        with tempfile.TemporaryDirectory() as tmp, fixture_env.patched_environment(Path(tmp), ROOT), \
             mock.patch.object(model_catalog, "read_catalogs", return_value=catalogs):
            path = model_config.user_path("codex")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(shared_tier_codex_table(), encoding="utf-8")
            model_settings.set_model("codex", "tier/deep", "keep")
            before = path.read_bytes()
            view = shell.panel_model_settings()["models"]["codex"]
            self.assertEqual(view["follow"]["tier/deep"]["state"], "keep")
            chosen = next(name for name, _ in view["choices"] if name != view["profiles"]["deep"][0])
            answer = shell.panel_model_settings([["codex", "profile", "deep", chosen, "high"]])
            self.assertEqual(answer["saved"], [0])
            saved = focus.read_model_config(refresh=False)
            states = {c["target"]: c["state"] for c in saved["follow"]["cells"]["codex"]}
            self.assertEqual(states.get("profile/deep", "follow"), "keep")
            self.assertEqual(states["tier/deep"], "keep")
            self.assertEqual(saved["profile_map"]["codex"]["deep"], [chosen, "high"])
            self.assertEqual(saved["profile_target"]["codex"]["balanced-deep"], "tier/deep")

            def other(contents):
                return [line for line in contents.splitlines(keepends=True)
                        if not line.startswith(b"CFG_MODEL_PROFILE_DEEP=")]

            self.assertEqual(other(path.read_bytes()), other(before))

    def test_shared_tier_follow_leaves_the_other_consumers_keep_in_place(self):
        import model_follow_mark
        import model_settings
        with self.shared_tier() as path:
            model_settings.set_model("codex", "tier/deep", "keep")
            before = model_follow_mark.read_marks(path.read_text())
            answer = shell.panel_model_settings([
                ["codex", "follow", "tier/deep", "follow", "deep"],
                ["codex", "profile", "deep", "gpt-6-luna", "high"]])
            self.assertEqual(answer["saved"], [0, 1])
            self.assertEqual(model_follow_mark.read_marks(path.read_text()), before)
            self.assertEqual(model_settings.parse_text(path.read_text())["CFG_MODEL_PROFILE_DEEP"],
                             "model/gpt-6-luna:high")

    def test_pair_is_not_split_on_invalid_model_or_stale_tier(self):
        import model_settings
        with self.shared_tier() as path:
            mark = ["codex", "follow", "tier/deep", "keep", "deep"]
            pick = ["codex", "profile", "deep", "gpt-6-luna", "high"]
            for changes in ([mark, [*pick[:-1], "invalid"]], [pick, [*mark[:3], "invalid", "deep"]]):
                before = path.read_bytes()
                self.assertEqual(shell.panel_model_settings(changes)["saved"], [])
                self.assertEqual(path.read_bytes(), before)
            # Another editor moved deep off the tier. Its other consumer
            # balanced-deep now heads the tier's follow row.
            stale = focus.read_model_config()
            model_settings.set_model("codex", "profile/deep", "gpt-6-astra@high")
            before = path.read_bytes()
            self.assertEqual(shell.panel_model_settings([pick, mark])["saved"], [])
            # A change after Fleet read the reference is caught by the setter too.
            with mock.patch.object(focus, "read_model_config", return_value=stale):
                self.assertEqual(shell.panel_model_settings([mark, pick])["saved"], [])
            self.assertEqual(path.read_bytes(), before)

    def test_fleet_sees_all_three_saved_profiles_and_windows(self):
        import model_config
        with tempfile.TemporaryDirectory() as tmp, fixture_env.patched_environment(Path(tmp), ROOT), \
             mock.patch.object(model_catalog, "read_catalogs", return_value={}):
            # OpenCode ships `deep` off; this test saves a model on every harness's `deep`.
            path = model_config.user_path("opencode")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(opencode_enabled_fixture.enabled_text(), encoding="utf-8")
            view = shell.panel_model_settings()["models"]
            changes = []
            for harness in ("claude", "codex", "opencode"):
                model, effort = view[harness]["profiles"]["deep"]
                changes.extend([[harness, "profile", "deep", model, "low" if effort == "high" else "high"],
                                [harness, "context-window", 600000]])
            answer = shell.panel_model_settings(changes)
            self.assertEqual(answer["saved"], list(range(6)))
            after = focus.read_model_config(refresh=False)
            for harness, _, name, model, effort in changes[::2]:
                self.assertEqual(after["profile_map"][harness][name], [model, effort])
                self.assertEqual(after["context"][harness], 600000)

    def test_only_displayed_variants_windows_and_the_exact_follow_target(self):
        from fleet.explorer.runtime import ExplorerRuntime
        data = {"profiles": ["deep"], "efforts": ["low", "high"], "context": {"opencode": 800000},
                "profile_map": {"opencode": {"deep": ["vendor/model", "fast"]}},
                "model_choices": {"opencode": ["vendor/model"]},
                "catalog_sources": {"opencode": {"state": "available", "variants": {"vendor/model": ["fast"]}}},
                "profile_target": {"opencode": {"deep": "tier/large"}},
                "token_units": {"800k": 800000, "750K": 750000}}
        focus.follow_into(data, [{"harness": "opencode", "cells": [
            {"target": "tier/large", "model": "vendor/model", "state": "follow", "why": "followed",
             "since": {"from": "vendor/old", "date": "2026-12-01", "effort_was": "slow"}}]}])
        settings = mock.Mock()
        settings.set_model.return_value = {"status": "changed"}
        with mock.patch.object(focus, "read_model_config", return_value=data), \
             mock.patch.object(ExplorerRuntime, "_model_settings_module", return_value=settings):
            view = shell.panel_model_settings()["models"]["opencode"]
            self.assertEqual(view["choices"], [["vendor/model", ("fast", "runtime-default")]])
            self.assertEqual(view["follow"]["tier/large"]["undo"], "vendor/old@slow")
            self.assertEqual(view["windows"], [800000])
            answer = shell.panel_model_settings([
                ["opencode", "profile", "deep", "vendor/model", "high"],
                ["opencode", "profile", "deep", "unknown", "fast"],
                ["opencode", "context-window", 750000],
                ["opencode", "follow", "profile/deep", "keep"],
                ["opencode", "follow", "tier/large", "vendor/wrong"]])
            self.assertFalse(answer["ok"])
            self.assertEqual(answer["saved"], [])
            settings.set_model.assert_not_called()
            # Restore and explicit selection each choose a model. The editor
            # keeps only the last choice; a contradictory batch writes neither.
            undo = ["opencode", "follow", "tier/large", "vendor/old@slow", "deep"]
            pick = ["opencode", "profile", "deep", "vendor/model", "fast"]
            self.assertEqual(shell.panel_model_settings([undo, pick])["saved"], [])
            self.assertTrue(shell.panel_model_settings([undo])["ok"])
            self.assertTrue(shell.panel_model_settings([pick])["ok"])
            self.assertEqual([call.args for call in settings.set_model.call_args_list],
                             [("opencode", "tier/large", "vendor/old@slow"),
                              ("opencode", "profile/deep", "vendor/model@fast")])

    def test_fleet_allocation_extras_round_trip(self):
        settings = shell._fleet_settings_module()
        with tempfile.TemporaryDirectory() as tmp, fixture_env.patched_environment(Path(tmp), ROOT):
            path = settings.config_path()
            settings.set_allocation({"window": 30}, config=path)   # seed the shipped user file
            values = shell.fleet_settings_values()
            self.assertEqual((values["allocation_owner_pref"], values["allocation_worker_pref"],
                              values["allocation_pref_weight"]), ("claude", "codex", 0.85))
            self.assertEqual((values["allocation_share_claude"], values["allocation_share_codex"],
                              values["allocation_share_opencode"]), (0.5, 1.0, 0.3))
            shell.fleet_settings_apply({"allocation_owner_pref": "opencode",
                                        "allocation_pref_weight": 0.65, "allocation_share_codex": 0.7})
            values = shell.fleet_settings_values()
            self.assertEqual((values["allocation_owner_pref"], values["allocation_pref_weight"],
                              values["allocation_share_codex"]), ("opencode", 0.65, 0.7))
            shell.fleet_settings_apply({"allocation_worker_pref": "none"})
            self.assertEqual(shell.fleet_settings_values()["allocation_worker_pref"], "none")
            self.assertIn("  depth_affinity:\n    owner: opencode\n", path.read_text())
            before = path.read_bytes()
            for bad in ({"allocation_owner_pref": "gemini"}, {"allocation_share_codex": 0},
                        {"allocation_share_codex": 1.5}, {"allocation_pref_weight": 0.4},
                        {"allocation_pref_weight": True}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    shell.fleet_settings_apply(bad)
            self.assertEqual(path.read_bytes(), before)

    def test_policy_data_reads_the_written_section_without_allocating(self):
        settings = shell._fleet_settings_module()
        with tempfile.TemporaryDirectory() as tmp, fixture_env.patched_environment(Path(tmp), ROOT):
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith(("AGENT_DISPATCH", "AGENT_SESSION_ROLE", "OPENCODE_DISPATCH"))}
            env["AGENT_ALLOCATION_POLICY_CALL"] = "0"      # this read must start no unit
            path = settings.config_path(env)
            settings.set_policy_text(["첫 문장이다."], config=path)
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"}):
                data = shell.allocation_panel_data(env)
            self.assertEqual(data["sentences"], ["첫 문장이다."])
            self.assertEqual(data["state"], "not_translated")
            self.assertEqual(data["counts"]["count"], 1)
            self.assertTrue(data["lines"][0].startswith("policy=방침 글 1문장"))
            self.assertTrue(any(line.startswith("preview") for line in data["preview"]))
            self.assertTrue(data["scenes"] and all(scene.get("pick") and scene.get("name") for scene in data["scenes"]))
            self.assertEqual(data["policyRows"], [])
            # The same read carries the per-tier candidates the panel edits.
            self.assertEqual(data["enabled"], ["claude", "codex", "opencode"])
            self.assertEqual(data["profiles"]["light"],
                             {"primary": ["claude", "codex", "opencode"], "relief": [],
                              "last_resort": [], "promote_relief_below": 0})
            self.assertEqual(data["profiles"]["deep"]["primary"], ["claude", "codex"])
            # A kept table: the short result rows carry the reading, not the sentence.
            import allocation_policy as policy_text
            folder = policy_text.state_dir(env)
            folder.mkdir(parents=True, exist_ok=True)
            sha = policy_text.text_sha(["첫 문장이다."])
            (folder / f"{policy_text.version_key(sha)}.table.json").write_text(json.dumps(
                {"policy_sha256": sha, "vocabulary": policy_text.VOCABULARY, "translated_at": 1797465120.0,
                 "rows": [{"n": 1, "unread": "meaning_unclear"}]}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"}):
                data = shell.allocation_panel_data(env)
            self.assertEqual(data["state"], "translated")
            self.assertEqual(data["policyRows"][0]["text"], "못 옮김: 뜻을 정하지 못함")
            settings.set_policy_text([], config=path)
            data = shell.allocation_panel_data(env)
            self.assertIsNone(data["sentences"])
            self.assertEqual(data["state"], "none")

    def test_fleet_reports_which_section_survived_a_partial_write(self):
        settings = shell._fleet_settings_module()
        saved = {}
        calls = []

        def write(values, *, config, section, dry_run=False):
            calls.append((section, dry_run))
            if section == "steward" and not dry_run:
                raise OSError("busy")

        with mock.patch.object(settings, "set_allocation", side_effect=write), self.assertRaises(OSError):
            shell.fleet_settings_apply({"allocation_gate": 70, "steward_interval": 3600}, committed=saved)
        self.assertEqual(saved, {"allocation_gate": 70})
        self.assertEqual(calls, [("allocation", True), ("steward", True), ("allocation", False), ("steward", False)])

    def test_fleet_tier_candidates_round_trip_and_refuse_bad_shapes(self):
        settings = shell._fleet_settings_module()
        with tempfile.TemporaryDirectory() as tmp, fixture_env.patched_environment(Path(tmp), ROOT):
            path = settings.config_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text((ROOT / "profiles/dispatch-defaults.yaml").read_text())
            before = path.read_text()
            shell.fleet_settings_apply({
                "allocation_tier_light_primary": ["opencode", "claude"],
                "allocation_tier_light_relief": ["codex"],
                "allocation_tier_light_last_resort": [],
                "allocation_tier_light_promote": 20})
            data = shell.allocation_panel_data()
            self.assertEqual(data["profiles"]["light"],
                             {"primary": ["opencode", "claude"], "relief": ["codex"],
                              "last_resort": [], "promote_relief_below": 20})
            self.assertEqual(data["profiles"]["mini"],
                             {"primary": ["claude", "codex", "opencode"], "relief": [],
                              "last_resort": [], "promote_relief_below": 0})
            module = settings._defaults_module()
            config = module.parse_yaml_subset(path.read_text())
            self.assertEqual(module.query_profile_policy(config, "light"), data["profiles"]["light"])
            # Only light's lines moved; the rest of the shipped file is byte-identical.
            light_at = before.index("\n  light:\n") + 1
            light_end = before.index("\n  mini:\n") + 1
            self.assertEqual(path.read_text().replace(
                "  light:\n    primary: [opencode, claude]\n    relief: [codex]\n"
                "    last_resort: []\n    promote_relief_below: 20\n",
                before[light_at:light_end]), before)
            settled = path.read_bytes()
            for bad in ({"allocation_tier_light_primary": ["gemini"]},
                        {"allocation_tier_light_primary": ["claude", "claude"]},
                        {"allocation_tier_light_primary": "claude"},
                        {"allocation_tier_light_promote": 101},
                        {"allocation_tier_light_promote": 1.5},
                        {"allocation_tier_light_promote": True},
                        {"allocation_tier_top_primary": ["claude"]},
                        {"allocation_tier_light_first": ["claude"]},
                        {"allocation_tier_light_primary": [["claude"]]}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    shell.fleet_settings_apply(bad)
            self.assertEqual(path.read_bytes(), settled)

    def test_fleet_tier_write_reports_committed_keys_on_a_partial_failure(self):
        settings = shell._fleet_settings_module()
        committed = {}

        def write(values, *, config, section, dry_run=False):
            if section == "steward" and not dry_run:
                raise OSError("busy")

        tiers = {"allocation_tier_mini_primary": ["opencode"],
                 "allocation_tier_mini_relief": ["codex", "claude"],
                 "allocation_tier_mini_last_resort": [],
                 "allocation_tier_mini_promote": 15}
        with mock.patch.object(settings, "set_allocation", side_effect=write), \
                self.assertRaises(OSError):
            shell.fleet_settings_apply({**tiers, "steward_interval": 3600}, committed=committed)
        self.assertEqual(committed, tiers)

    def test_editor(self):
        script = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const dir=process.argv[1],v=require(dir+'/panel-view.cjs'),ui=require(dir+'/settings-popup.cjs');
const labels=Object.fromEntries(Object.entries(require(dir+'/../../tools/i18n/messages.json').messages)
 .filter(([k])=>k.startsWith('fleet.session_panel.')).map(([k,x])=>[k.split('.').pop(),x.ko]));
const long='provider/'+('a'.repeat(90))+'END';
const models=Object.fromEntries(['claude','codex','opencode'].map(h=>[h,{profiles:{top:['x','high'],deep:['x','high']},
 choices:[['x',['low','high','max']],[long,['fast','slow']]],clearable:[],context:800000,windows:[600000,800000,1000000],
 follow:{'tier/top':{state:'follow',profile:'top',undo:'old@high'}}}]));
const s=ui.create({...v.defaults,side_width:38},labels);
const key=k=>ui.key(s,k),down='\x1b[B',right='\x1b[C',esc='\x1b',enter='\r';
const draw=(width=120,height=26,side=true)=>v.render({settings:s,width,height,side,model:{labels}});
const plain=a=>a.rows.map(row=>row.map(p=>p.text).join('')).join('\n');
const hit=action=>ui.press(s,draw().hits.find(h=>h.action===action).action);
const active=()=>ui.items(s)[s.index];
assert(plain(draw()).includes('읽는 중'));
key('\x1b[Z');key(right);assert.equal(ui.edits(s).length,0);
ui.loaded(s,'fleet',{ok:true,fleet:{...v.fleetDefaults,allocation_gate:0}});
ui.loaded(s,'models',{ok:true,models});
assert.equal(active().key,'allocation');
assert.deepEqual(draw(120,26,true),draw(120,26,false));
assert.deepEqual(draw(120,26).frame,{left:22,top:2,width:76,height:22});
for(const width of [32,38,80,120])for(const height of [8,14,24,40]){
 const a=draw(width,height),b=plain(a);assert(b.includes('▶')&&b.includes('s 저장')&&b.includes('Esc'),b);
 assert(a.frame.height<=height&&a.frame.width<=width);
 for(const row of b.split('\n'))assert([...row].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0)<=width,row);
}
key('/');key('간격');assert.equal(active().key,'steward_interval');key(enter);
assert.equal(s.page,'');assert.equal(s.index,6);
for(let i=0;i<6;i++)key('-');
assert(plain(draw()).includes('2시간 → 1시간'));
key('/');key('문턱');assert.equal(active().key,'allocation_gate');key(enter);
assert.equal(s.page,'allocation');
hit('row:2:up');assert.equal(s.value.allocation_gate,1);
hit('row:2:down');assert.equal(s.value.allocation_gate,0);
key(esc);assert.equal(s.page,'');assert.equal(active().key,'allocation');
key('/');key('steward');assert.equal(active().key,'steward_interval');key(esc);
key('\x1b[Z');assert.equal(active().key,'claude');key(down);key(enter);
assert.equal(s.page,'codex');key('\t');key(down);key(enter);key(down);key(enter);
assert.equal(s.pick.model,long);assert.deepEqual(ui.items(s).map(r=>r.name),['fast','slow']);
key(down);assert.equal(ui.edits(s).length,1);key(esc);assert.equal(active().name,long);
for(let i=0;i<16;i++)key(right);assert(plain(draw(38,24)).includes('END'));
key(enter);key(down);key(enter);assert.deepEqual(s.value['codex/profile/deep'],[long,'slow']);
assert.equal(ui.edits(s).length,2);assert(plain(draw()).includes('미저장 2'));
key('\x1b[A');assert.equal(active().target,'tier/top');key(right);assert.equal(s.value[active().follow],'old@high');
key('\t');key(right);assert.equal(s.value[active().key],1000000);
key(esc);key('d');assert.equal(s.value.steward_interval,7200);assert.equal(s.value.side_width,40);
assert.equal(s.value['codex/profile/deep'][1],'slow');key('/');key('간격');key(enter);key('-');
const calls=[];
async function write(op,settings){
 calls.push([op,settings]);
 if(op==='model-settings')return {ok:false,saved:[0,1],models:{...models,codex:{...models.codex,context:1000000}}};
 if(op==='display-settings')return {ok:true,settings:{...v.defaults,...settings,theme:'light'}};
 return {ok:true};
}
(async()=>{
 assert.equal(await ui.save(s,write),false);
 assert.deepEqual(calls[0],['fleet-settings',{steward_interval:6600}]);
 assert.deepEqual(calls[1][1],[['codex','profile','deep',long,'slow'],['codex','follow','tier/top','old@high','top'],['codex','context-window',1000000]]);
 assert.deepEqual(calls[2],['display-settings',{side_width:40}]);
 assert.equal(s.value.theme,'light');assert.equal(s.before.theme,'light');
 assert.equal(s.before.side_width,40);assert.deepEqual(s.failed,['codex/context-window']);
 assert(plain(draw()).includes('저장 실패'));assert.deepEqual(ui.edits(s),['codex/context-window']);
 assert.equal(await ui.save(s,async(op,values)=>{calls.push([op,values]);return {ok:true,saved:[0]};}),true);
 assert.deepEqual(calls.slice(3),[['model-settings',[['codex','context-window',1000000]]]]);
 assert.deepEqual(ui.edits(s),[]);

 // A partial save can return a catalog in which the old tier has another
 // consumer. Retrying may never silently redirect the user's choice there.
 const retry=ui.create(v.defaults,labels);
 ui.loaded(retry,'models',{ok:true,models});
 retry.value['codex/profile/top']=[long,'slow'];
 retry.value['codex/follow/tier/top']='keep';
 const sent=[];
 const moved={...models,codex:{...models.codex,follow:{'tier/top':{profile:'deep',state:'follow'}}}};
 assert.equal(await ui.save(retry,async(op,data)=>{sent.push(data);return {ok:false,saved:[],models:moved};}),false);
 assert.equal(await ui.save(retry,async(op,data)=>{sent.push(data);return {ok:true,saved:[0,1]};}),true);
 assert.deepEqual(sent[0],sent[1]);assert.equal(sent[1][1][4],'top');

 // The allocation folder: prefs, strength, shares, preview expansion.
 const alloc=ui.create(v.defaults,labels);
 ui.loaded(alloc,'fleet',{ok:true,fleet:{...v.fleetDefaults},policy:{sentences:['조건이 비슷하면 Claude에 더 맡긴다.'],
   reason:null,state:'translated',counts:{count:1,changes:0,same:1,unread:0},
   lines:['policy=방침 글 1문장 · 달라지는 문장 0 · 지금과 같은 문장 1 · 못 옮긴 문장 0 · 12-17 10:32에 옮김 · 실제 배정에는 아직 쓰지 않음',
   'policy.1=「조건이 비슷하면 Claude에 더 맡긴다.」 → 지금과 같음: 설정에 이미 하네스별 몫 claude 1 · codex 0.5'],
   preview:['preview=미리보기','preview.same=조건이 같을 때 — claude','preview.light=가벼운 일 — codex','preview.near=모두 가까울 때 — 남은 사용량 claude 7 · codex 12 → 더 적게 맡긴 쪽: codex · 최근에 덜 맡긴 쪽으로 길게 이어지는 문장입니다'],
   scenes:[{key:'same',name:'조건이 같을 때',pick:'claude',reason:'설정에서 더 많이 맡기는 쪽'},{key:'light',name:'가벼운 일',pick:'codex',reason:'최근에 덜 맡긴 쪽'},{key:'near',name:'모두 가까울 때',pick:'codex',reason:'최근에 덜 맡긴 쪽'}]}});
 const akey=k=>ui.key(alloc,k);
 const aplain=()=>v.render({settings:alloc,width:120,height:34,side:true,model:{labels}}).rows.map(r=>r.map(p=>p.text).join('')).join('\n');
 const aitem=key=>ui.items(alloc).findIndex(r=>r.key===key);
 alloc.index=aitem('allocation');akey(enter);assert.equal(alloc.page,'allocation');
 alloc.index=aitem('allocation_owner_pref');akey(right);assert.equal(alloc.value.allocation_owner_pref,'codex');
 akey('-');assert.equal(alloc.value.allocation_owner_pref,'claude');akey('-');assert.equal(alloc.value.allocation_owner_pref,'none');
 alloc.index=aitem('allocation_pref_weight');akey('-');assert.equal(alloc.value.allocation_pref_weight,0.65);
 alloc.index=aitem('allocation_share_codex');akey('-');assert.equal(alloc.value.allocation_share_codex,0.7);
 assert(aplain().includes('방침 글 1문장 · 달라짐 0'));assert(aplain().includes('Enter 편집'));
 alloc.index=aitem('allocation_preview_all');
  assert(aplain().includes('장면 3개 모두 보기'));assert(aplain().includes('claude · 설정에서 더 많이 맡기는 쪽'));
  const sceneOrder=aplain().split('\n');assert(sceneOrder.findIndex(l=>l.includes('claude ·'))<sceneOrder.findIndex(l=>l.includes('장면 3개 모두 보기')));
  akey(enter);assert.equal(alloc.sceneOpen,true);assert(aplain().includes('문장입니다'));
 assert(aplain().includes('조건이 같을 때'));assert(aplain().includes('가벼운 일'));
 akey(esc);assert.equal(alloc.sceneOpen,false);assert.equal(alloc.page,'allocation');
 // The policy editor: Ctrl+J, Esc keeps the draft, Enter names the save, and a
 // translation in flight never stops the panel.
 alloc.index=aitem('allocation_policy');akey(enter);assert.equal(alloc.policyOpen,true);
 assert.equal(alloc.policyDraft,'조건이 비슷하면 Claude에 더 맡긴다.');
 const edraw=()=>v.render({settings:alloc,width:160,height:34,side:true,model:{labels}});
 const eplain=()=>edraw().rows.map(r=>r.map(p=>p.text).join('')).join('\n');
 assert(edraw().frame.width<=132);assert(eplain().includes('Enter 저장'));
  assert(eplain().includes('1 지금과 같음: 설정에 이미 하네스별 몫 claude 1 · codex 0.5'));
  assert(!eplain().includes('「조건이'));
 akey('\n');akey('새');akey(' 문장이다.');assert.equal(alloc.policyDraft.split('\n').length,2);
 akey(esc);assert.equal(alloc.policyOpen,false);assert(alloc.policyDraft.includes('새 문장이다.'));
 akey(enter);assert.equal(alloc.policyOpen,true);assert(alloc.policyDraft.includes('새 문장이다.'));
 ui.press(alloc,'popup-close');assert.equal(alloc.policyOpen,false);assert(alloc.policyDraft.includes('새 문장이다.'));
 akey(enter);assert.equal(alloc.policyOpen,true);
 assert.equal(akey(enter),'policy-save');
 let release;const pending=new Promise(r=>release=r);const policySent=[];
 const saving=ui.savePolicy(alloc,async(op,payload)=>{policySent.push([op,payload]);await pending;
   return {ok:true,policy:{sentences:['조건이 비슷하면 Claude에 더 맡긴다.','새 문장이다.'],reason:null,state:'translating',
   counts:{count:2,changes:0,same:0,unread:0},lines:['policy=방침 글 2문장 · 옮기는 중 · 지금 배정 그대로'],preview:[]}};});
 assert.equal(alloc.policySaving,true);
 assert.deepEqual(policySent,[['allocation-policy',{sentences:['조건이 비슷하면 Claude에 더 맡긴다.','새 문장이다.']}]]);
 assert(eplain().includes('옮기는 중'));
 akey('!');assert.equal(alloc.policyDraft.endsWith('!'),true);
 assert.equal(akey(enter),undefined);
 release();assert.equal(await saving,true);assert.equal(alloc.policySaving,false);
 assert.equal(alloc.policyData.state,'translating');assert(eplain().includes('옮기는 중'));
 alloc.policyDraft='';alloc.policyCaret=0;akey(Array(45).fill('문장이다.').join('\n'));
 assert.equal(alloc.policyDraft.split('\n').filter(Boolean).length,40);
 alloc.policyDraft='';alloc.policyCaret=0;akey('가'.repeat(310));
 assert.equal([...alloc.policyDraft].length,300);

 // Tier candidates: the allocation row, the grade list, one grade's bands and
 // threshold, the append-at-the-end move, and the save payload naming one grade whole.
 const tiers=ui.create(v.defaults,labels);
 ui.loaded(tiers,'fleet',{ok:true,fleet:{...v.fleetDefaults},policy:{sentences:null,reason:null,state:'none',
   counts:null,lines:[],preview:[],scenes:[],policyRows:[],enabled:['claude','codex','opencode'],profiles:{
   deep:{primary:['claude','codex'],relief:[],last_resort:[],promote_relief_below:0},
   'balanced-deep':{primary:['claude','codex'],relief:[],last_resort:['opencode'],promote_relief_below:0},
   balanced:{primary:['claude','codex'],relief:[],last_resort:['opencode'],promote_relief_below:0},
   light:{primary:['claude','codex'],relief:[],last_resort:['opencode'],promote_relief_below:0},
   mini:{primary:['claude','opencode'],relief:['codex'],last_resort:[],promote_relief_below:15}}}});
 const tkey=k=>ui.key(tiers,k),tleft='\x1b[D';
 const tplain=()=>v.render({settings:tiers,width:120,height:34,side:true,model:{labels}})
   .rows.map(r=>r.map(p=>p.text).join('')).join('\n');
 const titem=pred=>ui.items(tiers).findIndex(pred);
 tiers.index=titem(r=>r.key==='allocation');tkey(enter);assert.equal(tiers.page,'allocation');
 const tiersRow=ui.items(tiers).find(r=>r.tiers);
 assert.equal(tiersRow.name,'등급별 후보');
 assert(tiersRow.summary.includes('mini: codex 모자랄 때'),tiersRow.summary);
 assert(tiersRow.summary.includes('opencode 마지막'),tiersRow.summary);
 tiers.index=titem(r=>r.tiers);tkey(enter);assert.equal(tiers.page,'tiers');
 assert.deepEqual(ui.items(tiers).map(r=>r.name),['deep','balanced-deep','balanced','light','mini']);
 assert.equal(ui.items(tiers).find(r=>r.tierList==='deep').summary,'먼저 claude · codex');
 assert.equal(ui.items(tiers).find(r=>r.tierList==='light').summary,'먼저 claude · codex │ 마지막 opencode');
 assert.equal(ui.items(tiers).find(r=>r.tierList==='mini').summary,'먼저 claude · opencode │ 모자랄 때(15% 아래) codex');
 tiers.index=titem(r=>r.tierList==='mini');tkey(enter);
 assert.equal(tiers.page,'tier');assert.equal(tiers.tierGrade,'mini');
 assert.deepEqual(ui.items(tiers).map(r=>r.name),['claude','codex','opencode','「모자랄 때」로 넘기는 문턱']);
 assert(tplain().includes('‹ 먼저 ›'));assert(tplain().includes('‹ 모자랄 때 ›'));assert(tplain().includes('‹ 15% ›'));
 // Moving opencode appends it after codex in relief; the others keep their order.
 tiers.index=titem(r=>r.tierHarness==='opencode');tkey(right);
 assert.deepEqual(tiers.value['allocation_tier_mini_relief'],['codex','opencode']);
 assert.deepEqual(tiers.value['allocation_tier_mini_primary'],['claude']);
 tkey(esc);assert.equal(tiers.page,'tiers');assert.equal(ui.items(tiers)[tiers.index].tierList,'mini');
 tkey(esc);assert.equal(tiers.page,'allocation');assert(ui.items(tiers)[tiers.index].tiers);
 // The draft survives the round trip; light moves and its threshold join the save.
 tiers.index=titem(r=>r.tiers);tkey(enter);
 tiers.index=titem(r=>r.tierList==='light');tkey(enter);
 tiers.index=titem(r=>r.tierHarness==='opencode');tkey(tleft);
 assert.deepEqual(tiers.value['allocation_tier_light_relief'],['opencode']);
 assert.deepEqual(tiers.value['allocation_tier_light_last_resort'],[]);
 tiers.index=titem(r=>r.tierHarness==='claude');tkey(right);
 assert.deepEqual(tiers.value['allocation_tier_light_relief'],['opencode','claude']);
 assert.deepEqual(tiers.value['allocation_tier_light_primary'],['codex']);
 tiers.index=titem(r=>r.tierThreshold);tkey(right);tkey(right);
 assert.equal(tiers.value['allocation_tier_light_promote'],10);
 assert(tplain().includes('미저장'));
 const tcalls=[];
 assert.equal(await ui.save(tiers,async(op,payload)=>{tcalls.push([op,payload]);return {ok:true};}),true);
 assert.deepEqual(tcalls,[['fleet-settings',{
   allocation_tier_mini_primary:['claude'],allocation_tier_mini_relief:['codex','opencode'],
   allocation_tier_mini_last_resort:[],allocation_tier_mini_promote:15,
   allocation_tier_light_primary:['codex'],allocation_tier_light_relief:['opencode','claude'],
   allocation_tier_light_last_resort:[],allocation_tier_light_promote:10}]]);
 assert.deepEqual(ui.edits(tiers),[]);

 // All eight scenes at a 24-row screen, and a long editor scrolled to its last result.
 const big=ui.create(v.defaults,labels);
 const bigScenes=Array.from({length:8},(_,i)=>({key:'s'+i,name:'장면 '+(i+1),pick:'claude',reason:'까닭 '+(i+1)}));
 const bigPreview=['preview=미리보기',...Array.from({length:8},(_,i)=>'preview.s'+i+'=장면 '+(i+1)+' 설명 '+'낱말 '.repeat(80)+'끝'+(i+1)+'낱말입니다')];
 ui.loaded(big,'fleet',{ok:true,fleet:{...v.fleetDefaults},policy:{sentences:['첫 문장이다.'],reason:null,state:'translated',
   counts:{count:1,changes:0,same:1,unread:0},
   lines:['policy=방침 글 1문장 · 달라지는 문장 0 · 지금과 같은 문장 1 · 못 옮긴 문장 0 · 12-17 10:32에 옮김 · 실제 배정에는 아직 쓰지 않음',
   'policy.1=「첫 문장이다.」 → 지금과 같음: 설정에 이미','compare=장면 8개 · 달라짐 0 · 같음 8 (지어낸 사실을 넣은 결과 · 실제 배정과 무관)',
   'compare.s0=첫 장면 비교 줄입니다','compare.s7=마지막 장면 비교 줄입니다'],
   preview:bigPreview,scenes:bigScenes,policyRows:[{n:1,state:'same',text:'지금과 같음: 설정에 이미'}]}});
 const bkey=k=>ui.key(big,k);
 const bplain=()=>v.render({settings:big,width:160,height:24,side:true,model:{labels}}).rows.map(r=>r.map(p=>p.text).join('')).join('\n');
 big.index=ui.items(big).findIndex(r=>r.key==='allocation');bkey(enter);
 big.index=ui.items(big).findIndex(r=>r.key==='allocation_preview_all');bkey(enter);
 assert.equal(big.sceneOpen,true);
 assert(bplain().includes('장면 1 설명'));assert(!bplain().includes('끝8낱말입니다'));
 bkey('\x1b[6~');assert(bplain().includes('끝8낱말입니다'));
 bkey('\x1b[5~');assert(bplain().includes('장면 1 설명'));
 bkey('\x1b[6~');bkey('\x1b[6~');assert(bplain().includes('끝8낱말입니다'));
 bkey(esc);assert.equal(big.sceneOpen,false);
 big.index=ui.items(big).findIndex(r=>r.policy);bkey(enter);
 big.policyDraft=Array.from({length:30},(_,i)=>'긴 문장 '+(i+1)+' 입니다.').join('\n');big.policyCaret=[...big.policyDraft].length;
 assert(!bplain().includes('장면 8개 · 달라짐'));
 bkey('\x1b[6~');bkey('\x1b[6~');assert(bplain().includes('장면 8개 · 달라짐'));
 bkey('\t');assert.equal(big.sceneOpen,true);assert.equal(big.sceneReturn,'editor');
 assert(bplain().includes('마지막 장면 비교 줄입니다'));
 const kept=big.policyDraft;bkey(esc);assert.equal(big.sceneOpen,false);assert.equal(big.policyOpen,true);assert.equal(big.policyDraft,kept);
 // 12-22: PgDn pressed past the end stops there, so one PgUp moves back at once (each press used to have to be undone); so does PgUp at the top.
 bplain();for(let i=0;i<6;i++){bkey('\x1b[6~');bplain();}
 const bottom=bplain();assert(bottom.includes('장면 8개 · 달라짐'));
 bkey('\x1b[5~');assert.notEqual(bplain(),bottom,'one PgUp leaves the last page');
 for(let i=0;i<6;i++){bkey('\x1b[5~');bplain();}
 const top=bplain();assert(top.includes('긴 문장 1 입니다.'));bkey('\x1b[6~');assert.notEqual(bplain(),top);

 // Real host input, including split UTF-8, paste delimiters and a read from a dismissed opening.
 const src=fs.readFileSync(dir+'/host.cjs','utf8'),readers=[],writes=[];
 const context={settingsPopup:ui,settings:null,displayConfiguration:v.defaults,epoch:0,block:{leave(){}},
   queueDisplay(){},queueLayout(){},setTimeout,clearTimeout,foldByHand(){},panelView:v,
   source:()=>new Promise(resolve=>readers.push(resolve)),
   readAction:(req,op)=>{if(req.action==='write')writes.push([op,req]);return Promise.resolve({ok:false});}};
 vm.createContext(context);
 vm.runInContext(src.slice(src.indexOf('function openSettings(){'),src.indexOf('function panelMouse(')),context);
 context.openSettings();context.cancelSettings();context.openSettings();
 readers[0]({ok:true,fleet:{...v.fleetDefaults,allocation_gate:55}});await Promise.resolve();
 assert.equal(context.settings.fleetBefore,null);readers[1]({ok:true,fleet:v.fleetDefaults});await Promise.resolve();
 context.settings.labels=labels;
 for(const byte of Buffer.from('/\x1b[200~간격\x1b[201~\r-'))context.settingsInput(Buffer.from([byte]));
 assert.equal(context.settings.value.steward_interval,6600);
 context.settingsInput(Buffer.from('\x1b[200~s\r\x1b[201~'));context.cancelSettings();assert.deepEqual(writes,[]);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        done = subprocess.run(["node", "-e", script, str(ROOT / "utilities/session-shell")],
                              capture_output=True, text=True, timeout=20)
        self.assertEqual(done.returncode, 0, done.stderr)


ALL = ("claude", "codex", "opencode")
SIGNED = {"claude": """echo '{"loggedIn": true}'""", "codex": "echo 'Logged in using ChatGPT'",
          "opencode": "echo '\u25cf  go api'"}   # (OpenCode 1; for 2 the check reads its login table and calls nothing)
OUT = {"claude": """echo '{"loggedIn": false}'; exit 1""", "codex": "echo 'Not logged in'; exit 1",
       "opencode": "echo 'No credentials'"}
LOGIN = {"claude": "claude auth login", "codex": "codex login", "opencode": "opencode auth login"}
WINDOW = r"""
const [dir,given]=process.argv.slice(1),view=require(dir+'/panel-view.cjs'),ui=require(dir+'/settings-popup.cjs');
const {labels,styles}=JSON.parse(given),down='\x1b[B',right='\x1b[C',left='\x1b[D',enter='\r',esc='\x1b';
let s=ui.create({...view.defaults},labels),answered,more={},size=[80,26];
const key=k=>ui.key(s,k),say=value=>process.stdout.write(JSON.stringify(value)+'\n');
const ask=(action,op,settings)=>new Promise(resolve=>{answered=resolve;say({op,action,settings});});
const write=(op,settings)=>ask('write',op,settings),save=()=>ui.save(s,write);
const read=async(...kinds)=>{for(const kind of kinds)ui.loaded(s,kind,await ask('read',{fleet:'fleet-settings',harnesses:'harness-settings'}[kind]));};
const model={profiles:{deep:['m','high']},choices:[['m',['high']]],clearable:[],context:200000,windows:[200000],follow:{}};
const models=()=>ui.loaded(s,'models',{ok:true,models:{claude:model,codex:model,opencode:model}});
const draw=()=>view.render({settings:s,width:size[0],height:size[1],side:true,model:{labels,styles,...more}});
const lines=()=>draw().rows.map(row=>row.map(p=>p.text).join(''));
const line=word=>lines().find(row=>row.includes(word))||'';
const to=test=>{s.index=ui.items(s).findIndex(test);if(s.index<0)throw new Error('no such row');};
const into=h=>{while(s.page)key(esc);to(r=>r.key===h);key(enter);};
const flip=h=>{into(h);to(r=>r.connect===h);key(right);};
require('node:readline').createInterface({input:process.stdin}).on('line',async raw=>{
  const got=JSON.parse(raw);
  if(!got.js){answered(got.answer);return;}
  try{say({value:await eval('(async()=>{'+got.js+'})()')??null});}catch(e){say({error:String(e.stack)});}
});
"""


class WordsTest(unittest.TestCase):
    def test_the_window_is_sent_every_word_the_catalog_has_for_it(self):
        """12-30: "늘 최신" and "따라감" stood as `Newest` and `follow`, for the panel sent the words of a list kept by hand."""
        sys.path.insert(0, str(ROOT / "tools"))
        from fleet.session_panel import presentation
        name = "fleet.session_panel."
        words = {key[len(name):]: said for key, said in json.loads((ROOT / "tools/i18n/messages.json").read_text())["messages"].items()
                 if key.startswith(name + "gear_")}
        self.assertGreater(len(words), 80)
        for declared, lang in (("Korean", "ko"), ("English", "en")):
            with self.subTest(lang=lang), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": declared}):
                sent = presentation({}, {}, "claude", "", 40)["labels"]
                self.assertEqual({key: sent.get(key) for key in words}, {key: said[lang] for key, said in words.items()})


class HarnessConnectionTest(unittest.TestCase):
    """The window's connections: the editor itself, its reads and saves answered by the backend's operation
    over a throwaway settings file and stand-in agent CLIs."""

    def setUp(self):
        import harness_connect
        import routing_config
        self.connect, self.render = harness_connect, routing_config.render
        tmp = tempfile.TemporaryDirectory(prefix="gear-connect-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        node = subprocess.run(["sh", "-c", "command -v node"], capture_output=True, text=True, check=True).stdout.strip()
        env = fixture_env.build_environment(self.root, ROOT)
        fixture_env.prepare_environment(env)
        self.bin = self.root / "cli"
        self.bin.mkdir()
        env.update(PATH=f"{self.bin}:/usr/bin:/bin", FLEET_NOW_LANG="ko", TERM="xterm-256color", AGENT_ALLOCATION_POLICY_CALL="0")
        for name in ("DISPATCH_DEFAULTS_CONFIG", "NO_COLOR", "HEARTING_WORKER_HOME", "OPENCODE_RUNTIME_VERSION"):
            env.pop(name, None)
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.path = Path(env["XDG_CONFIG_HOME"]) / "hearting" / "dispatch-defaults.yaml"
        self.assertIn(self.root, self.path.parents)
        import paths
        for name in ALL:
            state = paths.harness_state_dir(name, "global")
            self.assertIn(self.root, state.parents)
            state.mkdir(parents=True, exist_ok=True)
            (state / "activation.json").write_text("{}")
            self.cli(name)
        parent = shell.process(os.getppid())
        self.binding = {"host_pid": parent["pid"], "host_start": parent["start"]}
        self.asked, self.node = [], node

    def cli(self, name, signed=True):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\necho \"$*\" >> '{self.root}/{name}.calls'\n"
                        f"case \"$1\" in --version) echo '1.2.3';; *) {(SIGNED if signed else OUT)[name]};; esac\n")
        path.chmod(0o755)

    def policy(self, enabled, text=None):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(text or self.render(enabled))
        return self.path.read_bytes()

    def config(self):
        return shell._fleet_settings_module()._defaults_module().parse_yaml_subset(self.path.read_text())

    def enabled(self):
        return self.config()["harnesses"]["enabled"]

    def open(self, *kinds, no_color=False):
        from fleet.palette import style_components
        from fleet.session_panel import presentation
        given = {"labels": presentation({}, {}, "claude", "", 40)["labels"],
                 "styles": {key: style_components(key, colors=256, no_color=no_color) for key in shell.PANEL_STYLE_KEYS}}
        self.window = subprocess.Popen([self.node, "-e", WINDOW, str(ROOT / "utilities/session-shell"), json.dumps(given)],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.window.stdout.close)
        self.addCleanup(self.window.wait)
        self.addCleanup(self.window.kill)
        self.addCleanup(self.window.stdin.close)
        self.js("models();await read(" + ",".join(map(repr, kinds or ("fleet", "harnesses"))) + ");")

    def js(self, code):
        def send(value):
            self.window.stdin.write(json.dumps(value) + "\n")
            self.window.stdin.flush()
        send({"js": code})
        while True:
            got = json.loads(self.window.stdout.readline())
            if "error" in got:
                self.fail(got["error"])
            if "op" not in got:
                return got["value"]
            self.asked.append((got["action"], got["op"], got.get("settings")))
            answer = shell._backend_operation({**got, "binding": self.binding})
            send({"answer": json.loads(json.dumps(answer))})

    def test_the_first_page_tells_each_connection_and_what_stands_in_its_way(self):
        self.policy(["claude", "codex"])
        self.cli("codex", signed=False)
        self.cli("opencode", signed=False)
        self.open()
        rows = self.js("return lines();")
        at = next(i for i, row in enumerate(rows) if " 하네스 ─" in row)
        self.assertRegex(rows[at + 1], r"● Claude +연결됨 +m · 200k  ›")
        self.assertRegex(rows[at + 2], r"● Codex +연결됨 · 로그인 필요 +m · 200k  ›")
        self.assertRegex(rows[at + 3], r"○ OpenCode +끊김 · 로그인 필요 +m · 200k  ›")
        self.assertIn("OpenCode · 끊김 — 배정 후보가 아닙니다. 열어서 연결합니다.",
                      self.js("to(r=>r.key==='opencode');return lines().join('\\n');"))
        self.assertIn("codex는 연결돼 있지만 로그인이 없어 일을 맡지 못합니다: codex login",
                      self.js("to(r=>r.key==='codex');return lines().join('\\n');"))
        (self.bin / "opencode").unlink()
        self.assertIn("끊김 · 설치 필요", self.js("await read('harnesses');return line('OpenCode ');"))

    def test_the_window_stands_and_works_before_the_clis_answer(self):
        self.policy(["claude", "codex"])
        self.open("fleet")
        self.assertEqual(self.js("return ['Claude','Codex','OpenCode'].map(line).map(row=>row.includes('확인 중'));"), [True] * 3)
        self.assertRegex(self.js("return line('OpenCode');"), r"○ OpenCode +끊김 · 확인 중")
        self.assertEqual(self.js("into('claude');return ['설치','로그인','하팅 쪽 파일'].map(line).map(row=>row.includes('확인 중'));"), [True] * 3)
        self.js("while(s.page)key(esc);to(r=>r.key==='steward_max');key(right);")       # other settings do not wait for them
        self.assertEqual(self.js("return ui.edits(s);"), ["steward_max"])
        shown = self.js("await read('harnesses');into('claude');return lines().join('\\n');")
        self.assertNotIn("확인 중", shown)
        self.assertRegex(shown, r"설치 +✓ claude 1\.2\.3")
        self.assertRegex(shown, r"로그인 +✓")
        self.assertRegex(shown, r"하팅 쪽 파일 +✓ 설치됨")
        self.assertIn("읽기 실패", self.js("ui.loaded(s,'harnesses',null);return line('설치');"))

    def test_the_host_asks_the_clis_once_per_opening_and_never_waits(self):
        src = (ROOT / "utilities/session-shell/host.cjs").read_text()
        script = r"""
const vm=require('node:vm'),dir=process.argv[1],asked=[];
const context={settingsPopup:require(dir+'/settings-popup.cjs'),settings:null,displayConfiguration:require(dir+'/panel-view.cjs').defaults,
  epoch:0,block:{leave(){}},queueDisplay(){},queueLayout(){},setTimeout,clearTimeout,source:()=>new Promise(()=>{}),
  readAction:(request,op,own)=>{asked.push([request.action,op,own]);return new Promise(()=>{});}};
vm.createContext(context);vm.runInContext(process.argv[2],context);context.openSettings();
for(let i=0;i<20;i++)context.settingsInput(Buffer.from('\x1b[B'));
console.log(JSON.stringify({open:!!context.settings,index:context.settings.index,asked:asked.filter(a=>a[1]==='harness-settings')}));
"""
        body = src[src.index("function openSettings(){"):src.index("function panelMouse(")]
        done = subprocess.run([self.node, "-e", script, str(ROOT / "utilities/session-shell"), body],
                              capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(done.stdout), {"open": True, "index": 4, "asked": [["read", "harness-settings", True]]})
        self.policy(["claude"])
        self.open()
        calls = lambda: {name: (self.root / f"{name}.calls").read_text().splitlines() for name in ALL}
        asked = calls()
        self.js("for(const h of ['claude','codex','opencode']){into(h);lines();}")
        self.assertEqual(calls(), asked)      # however long the window stands
        for name in ALL:
            self.assertEqual(len([call for call in asked[name] if call != "--version"]), 1, name)      # one sign-in question each

    def test_each_harness_connects_and_disconnects_on_save_and_the_rest_of_the_file_stays(self):
        text = self.render(ALL).replace("enabled: [claude, codex, opencode]", "enabled: [claude, codex, opencode]   # mine")
        for name in ALL:
            with self.subTest(name=name):
                rest = [other for other in ALL if other != name]
                before = self.policy(ALL, text)
                self.open()
                self.assertEqual(self.js(f"flip('{name}');return [line('하팅에 연결').includes('‹ 끊김 ›'),line('찾기').includes('미저장 1')];"),
                                 [True, True])
                self.assertEqual(self.path.read_bytes(), before)      # nothing is written before `s`
                self.assertTrue(self.js("return save();"))
                self.assertEqual(self.enabled(), rest)
                other = lambda contents: [line for line in contents.splitlines() if "enabled:" not in line]
                self.assertEqual(other(self.path.read_text()), other(text))
                self.assertRegex(self.path.read_text(), r"enabled: \[\w+, \w+\] +# mine\n")
                self.open()
                self.assertIn("○", self.js("return line('" + {"claude": "Claude", "codex": "Codex", "opencode": "OpenCode"}[name] + "');"))
                self.assertTrue(self.js(f"flip('{name}');return save();"))
                self.assertEqual(sorted(self.enabled()), sorted(ALL))

    def test_a_connection_brings_the_usual_place_but_not_over_one_just_given(self):
        self.policy(["claude"])      # a file made while only claude was here names codex nowhere
        self.open()
        self.assertTrue(self.js("flip('codex');return save();"))
        self.assertEqual(self.config()["profiles"], shell._fleet_settings_module()._defaults_module().parse_yaml_subset(
            self.render(["claude", "codex"]))["profiles"])
        self.policy(["claude"])
        self.open()
        self.assertTrue(self.js("s.value.allocation_tier_light_primary=['claude','codex'];flip('codex');return save();"))
        self.assertEqual([(tier, bands["primary"]) for tier, bands in self.config()["profiles"].items() if "codex" in bands["primary"]],
                         [("light", ["claude", "codex"])])

    def test_the_last_one_stays_and_says_why_unless_another_comes_in_with_the_same_save(self):
        before = self.policy(["claude"])
        self.open()
        shown = self.js("flip('claude');const ok=await save();return [ok,lines().join('\\n')];")
        self.assertFalse(shown[0])
        self.assertIn("* claude는 마지막으로 남은 연결이라 끊을 수 없습니다.", shown[1])
        self.assertIn("저장 실패 1", shown[1])
        narrow = self.js("size=[60,26];const at60=lines();size=[80,26];return at60;")      # what to do is not cut short there
        self.assertTrue(any("다른 하네스를 이어 주세요: hearting connect " in row for row in narrow), narrow)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertTrue(self.js("flip('codex');return save();"))      # the refused choice is still held, and now it can go
        self.assertEqual(self.enabled(), ["codex"])

    def test_no_sign_in_does_not_connect_and_says_what_to_do(self):
        for name in ALL:
            with self.subTest(name=name):
                other = next(h for h in ALL if h != name)
                before = self.policy([other])
                self.cli(name, signed=False)
                self.open()
                need = f"{name}는 로그인이 필요합니다: {LOGIN[name]}"
                self.assertIn(f"✕ 터미널에서 {LOGIN[name]}", self.js(f"into('{name}');return line('로그인 ');"))
                self.assertIn("로그인이 확인되면 ←→로 연결합니다.", self.js("return lines().join('\\n');"))
                self.assertIn(need, self.js(f"flip('{name}');return lines().join('\\n');"))      # told at once, judged on save
                shown = self.js("return [await save(),lines().join('\\n')];")
                self.assertFalse(shown[0])
                self.assertIn(need, shown[1])
                self.assertEqual(self.path.read_bytes(), before)
                self.cli(name)      # signed in at a terminal meanwhile: the same `s` connects
                self.assertTrue(self.js("return save();"))
                self.assertIn(name, self.enabled())

    def test_a_missing_cli_and_files_that_would_not_go_in_say_so(self):
        import installer
        import paths
        self.policy(["claude"])
        (self.bin / "codex").unlink()
        (paths.harness_state_dir("opencode", "global") / "activation.json").unlink()
        self.open()
        self.assertIn("✕ 없음", self.js("into('codex');return line('설치 ');"))
        self.assertRegex(self.js("return line('로그인 ');"), r"로그인 +— ")
        self.assertIn("* codex는 명령이 없습니다. 설치하고 로그인한(codex login)", self.js("flip('codex');await save();return lines().join('\\n');"))
        self.js("key(right);")
        placed = []
        for code in (1, 0):
            with mock.patch.object(installer, "cmd_runtime", side_effect=lambda args: placed.append(args.runtime) or
                                   {"exit": code, "lines": ["what went wrong"]}):
                saved = self.js("if(!ui.edits(s).length)flip('opencode');return [await save(),lines().join('\\n')];")
            self.assertEqual(saved[0], not code)
            self.assertEqual("* opencode는 연결하지 않았습니다. 하팅 쪽 파일을 놓지 못했습니다." in saved[1], bool(code))
        self.assertEqual((len(placed), self.enabled()), (2, ["claude", "opencode"]))

    def test_a_sign_in_that_could_not_be_checked_is_not_called_missing(self):
        self.policy(["claude"])
        with mock.patch.object(self.connect, "_signed_in", return_value=None):
            self.open()
            self.assertIn("끊김 · 로그인 확인 못 함", self.js("return line('Codex');"))
            shown = self.js("into('codex');return lines().join('\\n');")
            self.assertIn("? 로그인 확인 못 함", shown)
            self.assertNotIn("로그인이 확인되면", shown)
            self.assertNotIn("✕ 터미널에서", shown)
            self.assertTrue(self.js("flip('codex');return save();"))      # as the command: the person asked, dispatch checks again
        self.assertEqual(self.enabled(), ["claude", "codex"])

    def test_cancel_writes_nothing(self):
        before = self.policy(["claude", "codex"])
        self.open()
        self.assertEqual(self.js("flip('codex');return [key(esc)??'',line('Codex').includes('▶*'),key(esc)];"), ["", True, "cancel"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual([asked for asked in self.asked if asked[0] == "write"], [])

    def test_what_another_window_changed_meanwhile_stays(self):
        self.policy(ALL)
        self.open()
        self.policy(ALL, self.path.read_text().replace("window: 30", "window: 12").replace(
            "enabled: [claude, codex, opencode]", "enabled: [claude, opencode]"))
        self.assertTrue(self.js("flip('opencode');return save();"))
        self.assertEqual((self.enabled(), self.config()["allocation"]["window"]), (["claude"], 12))
        # Refused by the list as it is now, the window shows that list, and an unsaved choice of its own stays.
        self.policy(ALL)
        self.open()
        self.policy(["claude"])
        self.assertFalse(self.js("s.value.steward_max=99;flip('claude');return save();"))
        self.assertEqual(self.js("while(s.page)key(esc);return [line('Codex').includes('○'),s.value.steward_max,s.value['connect:claude']];"),
                         [True, 99, False])
        self.assertEqual(self.enabled(), ["claude"])

    def test_a_harness_opens_without_its_models_and_a_broken_file_locks_the_choice(self):
        self.policy(["claude"])
        self.open()
        self.assertEqual(self.js("s.models=null;into('codex');const wait=line('프로필 ').length>0&&lines().join('').includes('읽는 중');"
                                 "s.models=false;to(r=>r.connect);key(right);return [wait,lines().join('').includes('읽기 실패'),s.value['connect:codex']];"),
                         [True, True, True])
        self.policy([], text="schema_version: 3\nharnesses:\n  enabled: []\n")
        self.open()
        self.assertEqual(self.js("flip('codex');return [ui.edits(s),line('하팅에 연결').includes('읽기 실패')];"), [[], True])

    def test_usage_stands_only_where_the_panel_already_has_it(self):
        self.policy(["claude"])
        self.open()
        self.assertEqual(self.js("into('codex');return line('사용량');"), "")
        self.js("more={usage:[{harness:'codex',parts:[{text:'5h '},{text:'12%'}]},{harness:'claude',parts:[]}]};")
        self.assertRegex(self.js("return line('사용량');"), r"사용량 +5h 12%")
        self.assertEqual(self.js("into('claude');return line('사용량');"), "")
        self.assertEqual({op for _action, op, _settings in self.asked}, {"fleet-settings", "harness-settings"})

    def test_narrow_and_short_windows_and_no_color_still_read(self):
        self.policy(["claude", "codex"])
        self.cli("opencode", signed=False)
        self.open(no_color=True)
        self.js("more={no_color:true,colors:8};")
        for width in (32, 38, 60, 80, 120):
            for height in (8, 14, 24, 40):
                with self.subTest(width=width, height=height):
                    got = self.js(f"size=[{width},{height}];while(s.page)key(esc);const all=[];"
                                  "for(const h of ['claude','opencode']){to(r=>r.key===h);all.push(...lines(),line('▶'));key(enter);"
                                  "for(let i=0;i<4;i++){all.push(...lines(),line('▶'));key(down);}key(esc);}return all;")
                    for row in got:
                        self.assertLessEqual(sum(2 if ord(c) > 0x2E7F else 1 for c in row), width, row)
                    chosen = [row for row in got if "▶" in row]
                    for words in (("● Claude", "연결됨"), ("○ OpenCode", "끊김"), ("하팅에 연결", "‹ 끊김 ›"), ("로그인", "✕"), ("하팅 쪽 파일", "✓")):
                        self.assertTrue(any(all(word in row for word in words) for row in chosen), (words, chosen))
        self.assertEqual(self.js("return draw().rows.flat().filter(p=>p.foreground!=null&&p.foreground!==-1||p.background!=null&&p.background!==-1).length;"), 0)
        self.assertIn("끊김 · 로그인 필요", self.js("size=[60,24];while(s.page)key(esc);return line('OpenCode');"))
        # Short of cells the model at the right end gives way, never the state or the mark that the row opens.
        self.assertRegex(self.js("s.value['opencode/profile/deep']=['a-model-with-a-long-name','high'];return line('OpenCode');"),
                         r"끊김 · 로그인 필요 +a-model\S*…  ›")

    def test_the_window_and_the_command_share_their_words(self):
        self.policy(["claude", "codex"])
        self.cli("opencode", signed=False)
        self.open()
        t = self.connect.translator()
        table = "\n".join(self.connect.status(ALL)["lines"])
        labels = self.js("return labels;")
        for name, key in (("on", "on"), ("off", "off"), ("harness", "head.harness"), ("installed", "head.installed"),
                          ("signed_in", "head.signed_in"), ("connected", "head.connected")):
            self.assertEqual(labels["connect_" + name], t("connect." + key))
            self.assertIn(labels["connect_" + name], table)
        self.assertIn(self.js("return s.readings.opencode.hint;"), table)
        used = set(re.findall(r"(?:t\(|text\(s,|named\(s,)'((?:connect|why|files|harness|in|usage)_?\w*)'",
                                            (ROOT / "utilities/session-shell/settings-popup.cjs").read_text()))
        self.assertGreater(len(used), 10)
        self.assertEqual([key for key in sorted(used) if "gear_" + key not in labels and key not in labels and key not in ("connect_", "why_")], [])

    def test_only_a_choice_for_a_known_harness_is_taken(self):
        before = self.policy(["claude"])
        for bad in ({}, [], {"gemini": True}, {"codex": 1}, {"codex": "true"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                shell.panel_harness_settings(bad)
        self.assertEqual(self.path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
