"""The panel gear is the same modal editor on every side of a session."""
import os
import sys
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools"), str(ROOT / "tools/install")]
import session_shell as shell
import fixture_env
from fleet.explorer import focus, model_catalog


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
    def shared_tier(self):
        import model_config
        cells = [{"harness": "codex", "cells": [
            {"target": "tier/deep", "model": "original", "state": "follow", "followable": True}]}]
        with tempfile.TemporaryDirectory() as tmp, fixture_env.patched_environment(Path(tmp), ROOT), \
             mock.patch.object(model_catalog, "read_catalogs", return_value={}), \
             mock.patch.object(focus, "_read_follow", return_value=cells):
            path = model_config.user_path("codex")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((ROOT / "adapters/codex/config/models.conf").read_bytes())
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

    def test_model_only_keeps_the_shared_tiers_update_preference(self):
        import model_config
        import model_settings
        catalogs = {h: model_catalog.ModelCatalog(h, state="unavailable", source="fixture", observed_at=1)
                    for h in shell.HARNESSES}
        with tempfile.TemporaryDirectory() as tmp, fixture_env.patched_environment(Path(tmp), ROOT), \
             mock.patch.object(model_catalog, "read_catalogs", return_value=catalogs):
            path = model_config.user_path("codex")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((ROOT / "adapters/codex/config/models.conf").read_bytes())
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
        with tempfile.TemporaryDirectory() as tmp, fixture_env.patched_environment(Path(tmp), ROOT), \
             mock.patch.object(model_catalog, "read_catalogs", return_value={}):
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
assert.equal(s.page,'codex');key(down);key(enter);key(down);key(enter);
assert.equal(s.pick.model,long);assert.deepEqual(ui.items(s).map(r=>r.name),['fast','slow']);
key(down);assert.equal(ui.edits(s).length,1);key(esc);assert.equal(active().name,long);
for(let i=0;i<16;i++)key(right);assert(plain(draw(38,24)).includes('END'));
key(enter);key(down);key(enter);assert.deepEqual(s.value['codex/profile/deep'],[long,'slow']);
assert.equal(ui.edits(s).length,2);assert(plain(draw()).includes('미저장 2'));
key('\t');assert.equal(active().target,'tier/top');key(right);assert.equal(s.value[active().key],'old@high');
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


if __name__ == "__main__":
    unittest.main()
