#!/usr/bin/env python3
"""SD-88 behavioral regressions; fixtures never launch a model."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
import capability_route_nodes as NODES
import model_profile as P
import model_config as C
import replica_batch_contract as B
from split_module_fixture import patch_split


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / "utilities" / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

F = load("route_fixtures", "capability_route.test.py")
R = F.R
A = load("adhoc", "compose-route.py")
D = load("defaults", "dispatch-defaults.py")


def demand(judgment="predetermined", scope="short-local", **extra):
    return {"schema_version": 1, "judgment_requirement": judgment,
            "execution_scope": scope, "judgment_reason": "Approved decision recorded in the task.",
            "execution_reason": "Execute the declared fixture steps.",
            "evidence_refs": ["decision.md"], **extra}


class DemandSchema(unittest.TestCase):
    def test_six_cells_and_exact_floor_schema(self):
        for judgment, profiles, floor in (("predetermined", ("light", "balanced"), "none"),
                ("important", ("balanced-deep",)*2, "balanced-deep"),
                ("difficult-uncertain", ("deep",)*2, "deep")):
            for scope, profile in zip(P.DEMAND_SCOPES, profiles):
                row = P.resolve_profile_demand(demand(judgment, scope))
                self.assertEqual(row["resolved_profile"], profile)
                self.assertEqual(row["judgment_floor"], floor)
                P.validate_profile_selection(row, demand(judgment, scope), profile=profile)
                for field, value in (("reason", "forged"), ("judgment_floor", "unknown"),
                                     ("resolver_version", "future"), ("demand_digest", "sha256:bad")):
                    with self.subTest(field=field), self.assertRaises(P.ModelProfileError):
                        P.validate_profile_selection({**row, field: value}, demand(judgment, scope))

    def test_invalid_partial_inputs_cannot_become_legacy(self):
        invalid = [None, {}, {"schema_version": 1}, demand(schema_version=True),
                   demand("unknown"), demand(scope="unknown"), demand(judgment_reason=" "),
                   demand(execution_reason=""), demand(evidence_refs=[]), demand(evidence_refs=[1])]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(P.ModelProfileError):
                P.resolve_profile_demand(value)
        for value in (None, demand(), demand("important"), demand("difficult-uncertain")):
            for profile in P.KNOWN_PROFILES:
                row = P.resolve_profile_demand(value, explicit_profile=profile)
                self.assertEqual(row["resolved_profile"], profile)
                P.validate_profile_selection(row, value, profile=profile)
        with self.assertRaises(P.ModelProfileError):
            P.resolve_profile_demand(demand(), explicit_profile="unknown")
        row = P.resolve_profile_demand(None, explicit_profile="light", legacy=True, existing_versioned_stage=True)
        self.assertEqual(row["resolved_profile"], "light")
        self.assertIsNone(row["demand_digest"])
        self.assertEqual(row["reason"], "unannotated-existing-stage")

    def test_judgment_execution_handoff(self):
        decision = {"decision": "approved replacement", "evidence": "review.md",
                    "approved_scope": ["module-a", "module-b"], "stop_conditions": ["new policy choice"]}
        stages = [demand("important"), demand(scope="extended-multistep", evidence_refs=["decision.md"]),
                  demand("difficult-uncertain", evidence_refs=["new-policy-choice.md"]),
                  demand(evidence_refs=["redecision.md"])]
        self.assertTrue(decision["stop_conditions"])
        self.assertEqual([P.resolve_profile_demand(d)["resolved_profile"] for d in stages],
                         ["balanced-deep", "balanced", "deep", "light"])
        self.assertEqual(P.resolve_profile_demand(stages[2], explicit_profile="balanced")["resolved_profile"], "balanced")

    def test_user_whole_file_derivation_and_no_writeback(self):
        for adapter in C.ADAPTERS:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td); user = root / "agent-config/models.conf"; user.parent.mkdir()
                shipped = C.parse_config(C.shipped_path(adapter))
                original = {k:v for k,v in shipped.items() if k not in
                            {"CFG_MODEL_PROFILE_BALANCED", "CFG_MODEL_PROFILE_GRANULARITY_BALANCED"}}
                original["CFG_MODEL_PROFILE_LIGHT"] = "custom:medium" if adapter != "opencode" else "custom:budget-user"
                original["CFG_TIER_CUSTOM_MODEL"] = "my-model"
                original["CFG_TIER_CUSTOM_" + ("VARIANT" if adapter == "opencode" else "EFFORT")] = "different-tier-default"
                original["CFG_USER_CATALOG"] = "private-catalog"
                def write(values):
                    user.write_text("".join(k + "=" + json.dumps(v) + "\n" for k,v in values.items()))
                write(original); before=(user.read_bytes(), user.stat().st_mtime_ns)
                selected, receipt = C.resolve_config(adapter, runtime=root)
                self.assertEqual(receipt.source, "user")
                self.assertEqual(receipt.balanced_provenance, "derived-from-user-light")
                for key, value in original.items(): self.assertEqual(selected[key], value)
                point=P.resolve_profile_values(adapter, selected, "balanced")
                self.assertEqual(point["model"], "my-model")
                self.assertEqual(point["budget"], "budget-user" if adapter == "opencode" else "high")
                if adapter == "opencode": self.assertEqual(point["granularity"], "collapsed-balanced-to-light")
                self.assertEqual(before,(user.read_bytes(),user.stat().st_mtime_ns))
                explicit={**original,"CFG_MODEL_PROFILE_BALANCED":"custom:explicit-budget"}
                write(explicit); selected, receipt=C.resolve_config(adapter,runtime=root)
                self.assertEqual(receipt.balanced_provenance,"explicit")
                self.assertEqual(P.resolve_profile_values(adapter,selected,"balanced")["budget"],"explicit-budget")
                broken=dict(original); del broken["CFG_TIER_LIGHT_MODEL"]  # a tier every adapter declares and its wrappers read
                write(broken); selected,receipt=C.resolve_config(adapter,runtime=root)
                self.assertEqual(receipt.source,"shipped")
                self.assertEqual(selected,shipped)

    def test_user_policy_inheritance_explicit_and_invalid(self):
        config={"schema_version":3,"harnesses":{"enabled":["codex"]},
                "profiles":{name:{"primary":["codex"],"relief":[],"last_resort":[],
                                   "promote_relief_below":37} for name in ("deep","balanced-deep","light","mini")},
                "allocation":{"strategy":"balanced","window":30},"capabilities":{}}
        capmap=D.load_topology_capabilities(D.default_topology_path())
        self.assertEqual(D.validate(config,capmap),[])
        before=copy.deepcopy(config)
        self.assertEqual(D.query_profile_policy(config,"balanced"),D.query_profile_policy(config,"light"))
        self.assertEqual(config,before)
        config["profiles"]["balanced"]={**config["profiles"]["light"],"promote_relief_below":11}
        self.assertEqual(D.validate(config,capmap),[])
        self.assertEqual(D.query_profile_policy(config,"balanced")["promote_relief_below"],11)
        for value in (None, {}):
            config["profiles"]["balanced"]=value
            self.assertTrue(D.validate(config,capmap))
        # A band naming a disabled harness is a recommendation finding now, not a
        # structural error: it validates, warns, and the disabled entry is ignored.
        config["profiles"]["balanced"]={**config["profiles"]["light"], "primary":["claude"]}
        self.assertEqual(D.validate(config,capmap),[])
        self.assertTrue(any("names disabled harness 'claude'" in w for w in D.policy_warnings(config)))
        self.assertEqual(D.normalize_policy(config)["profiles"]["balanced"]["primary"],[])

    def test_batch_selection_pair_seal_and_legacy_digest(self):
        members=[{"assignment_sha256":"sha256:"+"a"*64,"attempt_id":f"att-{i}",
            "route_node":f"review-{i}","harness":h,"fallback_hop":"same-harness-headless",
            "fallback_ordinal":1,"model_profile":"light","perspective":f"perspective-{i}",
            "parallel_leg_index":i,"leg_class":"peer"} for i,h in enumerate(("codex","claude"))]
        def build(rows):
            return B.build_manifest(parallel_group="review",route_id="rt-fixture",
                parent_attempt_id="att-parent",independence="cross-harness",members=rows,
                realized_independence_axes=["cross-harness","perspective"])
        legacy,digest,_=build(members); before=json.dumps(legacy,sort_keys=True)
        self.assertEqual(B.verify_manifest(legacy)[1],digest)
        self.assertEqual(json.dumps(legacy,sort_keys=True),before)
        annotated=copy.deepcopy(members)
        for row in annotated:
            row["profile_demand"]=demand()
            row["profile_selection"]=P.resolve_profile_demand(row["profile_demand"])
        sealed,new_digest,_=build(annotated)
        self.assertNotEqual(digest,new_digest)
        self.assertEqual(B.verify_manifest(sealed)[1],new_digest)
        for broken in ("resolver_version","demand_digest","judgment_floor"):
            forged=copy.deepcopy(sealed);forged["members"][0]["profile_selection"][broken]="forged"
            with self.assertRaises(B.ReplicaBatchContractError): B.verify_manifest(forged)
        del annotated[0]["profile_demand"]
        with self.assertRaises(B.ReplicaBatchContractError): build(annotated)


class RouteDemand(unittest.TestCase):
    setUp=F.TestRoute.setUp
    _restore_agent_home=F.TestRoute._restore_agent_home
    args=F.TestRoute.args
    dispatch=F.TestRoute.dispatch
    nested=F.TestRoute.nested
    registered_headless=F.TestRoute.registered_headless

    def compile(self, **kwargs):
        return R.compile_route(**self.args(requested_intensity="standard", predicates=[],
            signals=["shared-contract"], transport="headless", inline_reason=None,
            dispatch_evidence=self.dispatch(self.nested()), **kwargs))

    def compose(self, **kwargs):
        options = dict(capability="autopilot-code", capability_mode="dev", shape="solo",
                       graph=None, slug="code-owner-profile", cwd=ROOT,
                       artifact_root=self._tmp_home.name, spec_read="fixture", unassigned=True,
                       registered_headless_evidence=self.registered_headless(),
                       dispatch_evidence=self.dispatch(self.nested()))
        return R.compose_route(**(options | kwargs))

    def test_quick_code_owner_seals_one_selection_and_opening_line(self):
        easy = demand(execution_reason="규칙이 정해진 한 곳 수정")
        cases = [
            ({}, "balanced", "product-default", "profile-demand/v2", "unknown", "난이도 근거 없음"),
            ({"profile_demands": {"one-shot": easy}}, "light", "matrix", "profile-demand/v1",
             "none", easy["execution_reason"]),
            ({"profile_demands": {"__owner__": demand("important")}}, "balanced-deep", "matrix",
             "profile-demand/v1", "balanced-deep", demand()["judgment_reason"]),
            ({"profile_demands": {"__owner__": demand("difficult-uncertain")}}, "deep", "matrix",
             "profile-demand/v1", "deep", demand()["judgment_reason"]),
            ({"profile_demands": {"one-shot": easy}, "profile": "deep"}, "deep", "explicit",
             "profile-demand/v1", "none", "등급 직접 지정"),
            ({"profile_demands": {"__owner__": easy}, "explicit_profiles": {"one-shot": "deep"}},
             "deep", "explicit", "profile-demand/v1", "none", "등급 직접 지정"),
        ]
        korean = R.UI_TEXT.translator("ko")
        for options, profile, source, resolver, floor, reason in cases:
            with self.subTest(options=options):
                route = self.compose(**options)
                node, = route["nodes"]
                selected = route["owner_profile_selection"]
                self.assertEqual((selected["source"], selected["resolver_version"], selected["judgment_floor"]),
                                 (source, resolver, floor))
                self.assertEqual((route["owner_model_profile"], node["model_profile"]), (profile, profile))
                self.assertEqual(node["profile_selection"], selected)
                self.assertEqual(node["profile_demand"], route["owner_profile_demand"])
                self.assertEqual(node.get("profile_explicit", False), source == "explicit")
                if not options:
                    self.assertEqual((selected["reason"], selected["demand_digest"]),
                                     ("no-difficulty-evidence", None))
                with mock.patch.object(R.UI_TEXT, "translator", return_value=korean):
                    line = R.compose_card(route).splitlines()[0]
                self.assertTrue(line.startswith("[경로]"))
                self.assertTrue(line.endswith(f"제작 owner {profile} · {reason}"), line)
                R.verify_route(route, ROOT)

    def test_quick_code_owner_keeps_a_model_pin_in_force(self):
        route = self.compose(profile_demands={"__owner__": demand()},
                             selection_pins={"owner": {"harness": "codex", "model": "fixture-model",
                                                       "effort": "high"}})
        R.verify_route(route, ROOT)
        self.assertEqual(route["owner_model_profile"], "light")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "route.json"
            path.write_text(json.dumps(route), encoding="utf-8")
            pin = P.route_selection_pin(path, adapter="codex", worker_type="owner")
        self.assertEqual((pin["status"], pin["model"], pin["effort"]), ("applied", "fixture-model", "high"))

    def test_same_owner_demand_in_solo_and_staged_leaves_review_profiles_alone(self):
        options = {"profile_demands": {"__owner__": demand("important")}}
        quick = self.compose(**options)
        solo_review = self.compose(intensity="standard", **options)
        staged = self.compose(shape="staged", graph="execute,impl-review,test,report", **options)
        self.assertEqual(quick["owner_profile_selection"], staged["owner_profile_selection"])
        self.assertEqual(quick["owner_profile_selection"], solo_review["owner_profile_selection"])
        self.assertEqual([n["id"] for n in quick["nodes"]], ["one-shot"])
        self.assertEqual([n["id"] for n in solo_review["nodes"]], ["impl-review", "one-shot"])
        self.assertEqual([n["id"] for n in staged["nodes"]], ["execute", "impl-review", "test", "report"])
        self.assertEqual(solo_review["nodes"][0]["model_profile"], "deep")
        self.assertEqual(staged["nodes"][1]["model_profile"], "light")
        for route in (quick, solo_review, staged):
            R.verify_route(route, ROOT)

    def test_old_quick_seals_and_continuations_keep_their_original_selection(self):
        with patch_split(R, "_quick_owner_profile", return_value=False):
            legacy_default = self.compose()
            legacy_demand = self.compose(profile_demands={"__owner__": demand()})
        current = self.compose(profile_demands={"one-shot": demand()})
        self.assertEqual(legacy_default["owner_model_profile"], "balanced-deep")
        self.assertEqual(legacy_demand["owner_profile_selection"]["source"], "matrix")
        self.assertEqual(legacy_demand["nodes"][0]["profile_selection"]["source"], "explicit")
        for source in (legacy_default, legacy_demand, current, self.compose()):
            with self.subTest(version=source["profile_selection_contract_version"],
                              source=source["owner_profile_selection"]["source"]):
                original = R.canonical(source)
                verified = R.verify_route(source, ROOT)
                self.assertTrue(verified["_registry_current"])
                continuation = R.build_continuation_route(
                    source, resume_from_node="one-shot", requested_boundary="one-shot",
                    reason="fixture retry", artifact_root=source["artifact_root"])
                for key in ("profile_selection_contract_version", "owner_model_profile",
                            "owner_profile_selection", "owner_profile_demand", "profile_demands"):
                    self.assertEqual(continuation[key], source[key])
                self.assertEqual(continuation["nodes"][0]["profile_selection"],
                                 source["nodes"][0]["profile_selection"])
                self.assertEqual(R.canonical(source), original)
                R.verify_route(continuation, ROOT)

    def test_compile_compose_same_resolver_and_hash_sensitivity(self):
        demands={"execute":demand("important")}
        route=self.compile(profile_demands=demands)
        R.verify_route(route,R.ROOT)
        # Both frame legs raise `frame-review`, and compose emits one binding
        # per raising node, so a graph naming both is refused as a gate bound
        # twice. This test is about the resolver, not the graph, so it composes
        # the widest graph compose can currently express.
        graph=",".join(n["id"] for n in R.TOPO.resolve_recipe(R.TOPO.load_registry(),"autopilot-code","dev")["standard_plus"]["nodes"]
                       if n["id"]!="frame-alternative")
        composed=R.compose_route(capability="autopilot-code",capability_mode="dev",shape="staged",graph=graph,
            slug="sd88",cwd=R.ROOT,artifact_root=R.ROOT, spec_read="fixture",profile_demands=demands,
            dispatch_evidence=self.dispatch(self.nested()),unassigned=True)
        R.verify_route(composed,R.ROOT)
        pick=lambda r:next(n for n in r["nodes"] if n["id"]=="execute")
        self.assertEqual(pick(route)["profile_selection"],pick(composed)["profile_selection"])
        for changed in (demand("important","extended-multistep"), demand("important",judgment_reason="A different important decision."), demand("important",execution_reason="A different approved procedure."), demand("important",evidence_refs=["another-decision.md"])):
            other=self.compile(profile_demands={"execute":changed})
            self.assertEqual(pick(other)["model_profile"],"balanced-deep")
            self.assertNotEqual(other["route_hash"],route["route_hash"])
        self.assertEqual(route["owner_profile_selection"]["source"],"legacy")

    def _compile_report_node(self, capability, mode, signal, node_id, **kwargs):
        route = R.compile_route(**self.args(capability=capability, capability_mode=mode,
            requested_intensity="standard", predicates=[], signals=[signal], transport="headless",
            inline_reason=None, dispatch_evidence=self.dispatch(self.nested()), **kwargs))
        R.verify_route(route, R.ROOT)
        return next(n for n in route["nodes"] if n["id"] == node_id)

    def test_reader_facing_report_nodes_default_to_balanced_deep(self):
        for capability, mode, signal, node_id, source in (
                ("autopilot-code", "dev", "shared-contract", "report", "matrix"),
                ("autopilot-lab", "eval", "resource-run", "report", "legacy"),
                ("autopilot-design", "default", "multi-write-scope", "handoff", "legacy"),
                ("autopilot-draft", "doc", "artifact-fanout", "finalize", "legacy")):
            node = self._compile_report_node(capability, mode, signal, node_id)
            self.assertEqual((node["model_profile"], node["role"]), ("balanced-deep", "deep editor"), capability)
            self.assertEqual(node["profile_selection"]["source"], source, capability)

    def test_report_default_yields_to_explicit_node_profile(self):
        node = self._compile_report_node("autopilot-code", "dev", "shared-contract", "report",
                                         explicit_profiles={"report": "light"})
        self.assertEqual(node["model_profile"], "light")
        self.assertEqual(node["profile_selection"]["source"], "explicit")
        self.assertEqual(node["profile_selection"]["reason"], "explicit-profile-choice")

    def test_owner_floor_unknown_target_and_partial_reject(self):
        for demands in ({"__owner__":{}},{"execute":{}},{"absent":demand()}):
            with self.assertRaises(ValueError): self.compile(profile_demands=demands)
        route = self.compile(profile_demands={"execute":demand("important")},explicit_profiles={"execute":"light"})
        self.assertEqual(next(n for n in route["nodes"] if n["id"] == "execute")["model_profile"], "light")
        R.verify_route(route, R.ROOT)

    def test_tamper_rejected_before_wrapper_spawn_and_legacy_hash_stays(self):
        route=self.compile(profile_demands={"execute":demand("important")})
        for field,value in (("judgment_floor","none"),("resolver_version","unsupported"),("reason","forged")):
            other=copy.deepcopy(route); node=next(n for n in other["nodes"] if n["id"]=="execute")
            node["profile_selection"][field]=value
            other["route_hash"]=R.route_hash(other);other["route_id"]="rt-"+other["route_hash"].split(":")[1][:16]
            with self.assertRaises(ValueError): R.verify_route(other,R.ROOT)
        legacy=copy.deepcopy(route)
        for key in ("profile_selection_contract_version","profile_demands","explicit_profiles","owner_profile_selection","owner_profile_demand"):
            legacy.pop(key,None)
        for node in legacy["nodes"]:
            node.pop("profile_selection",None);node.pop("profile_demand",None)
        legacy["route_hash"]=R.route_hash(legacy);legacy["route_id"]="rt-"+legacy["route_hash"].split(":")[1][:16]
        before=json.dumps(legacy,sort_keys=True)
        R.verify_route(legacy,R.ROOT)
        self.assertEqual(json.dumps(legacy,sort_keys=True),before)

    def test_ad_hoc_requires_full_annotation(self):
        units=[{"id":"write","unit":"editorial/report","write_scope":["pipeline_summary.md"],"gate":"code-report"}]
        kwargs=dict(topology_class="staged",quick_write_scope=[],quick_model_profile="balanced-deep",
                    gate_index=A.unit_io_gate_index(R.TOPO.load_registry()),cycle_anchors=["plans/<cycle>"])
        with self.assertRaisesRegex(ValueError,"profile-demand-required"):
            A.build_recipe("autopilot-code","dev",units,**kwargs)
        units[0]["profile_demand"]=demand(scope="extended-multistep")
        recipe=A.build_recipe("autopilot-code","dev",units,**kwargs)
        route=R.compile_composed_route(recipe,"dev","standard",R.ROOT,R.ROOT,
                tracked_gate_evidence=self.args()["tracked_gate_evidence"],
                dispatch_evidence=self.dispatch(self.nested()))
        self.assertEqual(route["nodes"][0]["model_profile"],"balanced")
        R.verify_route(route,R.ROOT)

    def test_forged_subgraph_marker_cannot_grant_legacy(self):
        recipe=copy.deepcopy(R.TOPO.resolve_recipe(R.TOPO.load_registry(),"autopilot-code","dev"))
        recipe["compose"]={"base_capability":"autopilot-code","shape":"staged",
                           "graph":["execute"],"unit_overrides":{}}
        self.assertFalse(R._versioned_subgraph(R.TOPO.load_registry(),recipe))
        with self.assertRaises(P.ModelProfileError):
            R.compile_composed_route(recipe,"dev","standard",R.ROOT,R.ROOT,
                tracked_gate_evidence=self.args()["tracked_gate_evidence"],
                dispatch_evidence=self.dispatch(self.nested()))

    def test_maps_and_declared_selection_cannot_disagree(self):
        route=self.compile(profile_demands={"execute":demand("important")})
        mutations=[lambda r:r["profile_demands"].update(execute=demand("difficult-uncertain")),
                   lambda r:r["explicit_profiles"].update(execute="deep"),
                   lambda r:r.update(owner_profile_demand=demand("difficult-uncertain"))]
        for mutate in mutations:
            forged=copy.deepcopy(route);mutate(forged)
            forged["route_hash"]=R.route_hash(forged)
            forged["route_id"]="rt-"+forged["route_hash"].split(":")[1][:16]
            with self.assertRaises(ValueError): R.verify_route(forged,R.ROOT)
        # Removing only the input map also cannot silently replace a versioned stage's annotation.
        forged=copy.deepcopy(route);forged["profile_demands"]={}
        forged["route_hash"]=R.route_hash(forged);forged["route_id"]="rt-"+forged["route_hash"].split(":")[1][:16]
        with self.assertRaisesRegex(ValueError,"node-profile-declaration-mismatch"):
            R.verify_route(forged,R.ROOT)

    def test_real_compile_and_compose_cli_demands(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td); evidence=root/"evidence.json"; demands=root/"demands.json"; explicit=root/"explicit.json"
            evidence.write_text(json.dumps(self.dispatch(self.nested())))
            demands.write_text(json.dumps({"execute":demand("important")}))
            explicit.write_text(json.dumps({"execute":"deep"}))
            env={k:v for k,v in os.environ.items() if not k.startswith(
                ("AGENT_DISPATCH_","AGENT_ARTIFACT_","AGENT_OWNER_ROUTE_","AGENT_ROUTE_"))}
            env.update(AGENT_HOME=str(ROOT),XDG_STATE_HOME=str(root/"state"),PYTHONDONTWRITEBYTECODE="1")
            common=["--slug","sd88-cli","--capability","autopilot-code","--capability-mode","dev",
                "--cwd",str(ROOT),"--artifact-root",str(root/"artifacts"),"--spec-read","fixture",
                "--drift-verdict","within-spec","--artifact-guard","fixture",
                "--dispatch-evidence",str(evidence),"--profile-demands",str(demands)]
            for action,extra,expected in (("compile",["--intensity","standard","--signal","shared-contract",
                    "--transport","headless","--tracking","tracked","--workflow-mode","tracked"],"balanced-deep"),
                    ("compose",["--full-record","--unassigned","--shape","staged","--graph","execute,report","--explicit-profiles",str(explicit)],"deep")):
                result=subprocess.run([sys.executable,str(ROOT/"utilities/capability-route.py"),action,*common,*extra],
                    capture_output=True,text=True,env=env)
                self.assertEqual(result.returncode,0,result.stdout+result.stderr)
                route=json.loads(result.stdout);node=next(n for n in route["nodes"] if n["id"]=="execute")
                self.assertEqual(node["model_profile"],expected)
                self.assertEqual(node["profile_selection"]["source"],"explicit" if action=="compose" else "matrix")
            result = subprocess.run([sys.executable, str(ROOT/"utilities/capability-route.py"), "compose",
                *common[:-2], "--unassigned", "--shape", "staged", "--graph", "frame,frame-alternative,test,report",
                "--profile", "light", "--full-record"], capture_output=True, text=True, env=env)
            self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
            route = json.loads(result.stdout)
            self.assertEqual(route["owner_model_profile"], "light")
            self.assertEqual({n["model_profile"] for n in route["nodes"]}, {"light"})
            self.assertEqual(route["profile_demands"], {})
            R.verify_route(route, ROOT)

    def test_continuation_keeps_only_remaining_demand_inputs(self):
        fixture=F.TestContinuation();fixture.setUp()
        try:
            with tempfile.TemporaryDirectory() as td:
                original=R.compile_route
                def compile_with_demands(*args, **kwargs):
                    return original(*args, **kwargs, profile_demands={"plan":demand("important"),"test":demand("important")})
                with mock.patch.object(R,"compile_route",side_effect=compile_with_demands):
                    source=fixture._source(Path(td))
                fixture._complete_prefix(source,"test",Path(td)/"evidence")
                continuation=fixture._build(source)
                self.assertEqual(set(continuation["profile_demands"]),{"test"})
                self.assertEqual(set(source["profile_demands"]),{"plan","test"})
                R.verify_route(continuation,source["cwd"])
        finally:
            fixture.doCleanups()



class OneShotProfileContractGuards(unittest.TestCase):
    """Edition-2 (shared one-shot) route checks that a forged or cut route must not slip past.

    Each case re-seals the hash, so the hash check is never what refuses it; the profile
    contract check itself must."""

    args = F.TestRoute.args
    registered_headless = F.TestRoute.registered_headless

    def setUp(self):
        F.TestRoute.setUp(self)
        self.addCleanup(self._restore_agent_home)

    _restore_agent_home = F.TestRoute._restore_agent_home

    def quick(self, **kw):
        return R.compile_route(**self.args(predicates=[], transport=None, inline_reason=None,
            registered_headless_evidence=self.registered_headless(), **kw))

    @staticmethod
    def one_shot(route):
        return next(n for n in route["nodes"] if n["id"] == "one-shot")

    @staticmethod
    def reseal(route):
        route["route_hash"] = R.route_hash(route)
        route["route_id"] = "rt-" + route["route_hash"].split(":", 1)[1][:16]
        return route

    def refused(self, route, mutate, code):
        forged = copy.deepcopy(route)
        mutate(forged)
        self.reseal(forged)
        with self.assertRaisesRegex(ValueError, "^" + code + "$"):
            R.verify_route(forged, R.ROOT)

    def test_edition_two_route_forgeries_are_refused_after_resealing(self):
        default = self.quick()
        explicit = self.quick(profile="deep")
        for route in (default, explicit):
            self.assertEqual(route["profile_selection_contract_version"], 3)
            R.verify_route(route, R.ROOT)  # the control: the unforged route passes
        self.assertIsNone(self.one_shot(default).get("profile_explicit"))
        self.assertIs(self.one_shot(explicit).get("profile_explicit"), True)
        unsupported = "profile-selection-version-unsupported"
        conflict = "owner-node-profile-selection-conflict:one-shot"

        def selection(key, value):
            return lambda r: self.one_shot(r)["profile_selection"].update({key: value})

        def drop_explicit(route):
            self.one_shot(route).pop("profile_explicit")

        cases = [
            # (a) edition 2 is read under its own scope: on another recipe it is refused
            ("edition 2 on another recipe", default, lambda r: r.update(
                capability="autopilot-spec", capability_mode="api", profile_selection_contract_version=2), unsupported),
            # (b) the shared node's selection must be the owner's
            ("selection reason", default, selection("reason", "forged"), conflict),
            ("selection source", default, selection("source", "explicit"), conflict),
            ("selection source (explicit route)", explicit, selection("source", "product-default"), conflict),
            # (c) profile_explicit added or removed
            ("explicit added", default, lambda r: self.one_shot(r).update(profile_explicit=True), conflict),
            ("explicit removed", explicit, drop_explicit, conflict),
            # (d) a demand the owner never carried
            ("demand added", default, lambda r: self.one_shot(r).update(profile_demand=demand()), conflict),
        ]
        for label, route, mutate, code in cases:
            with self.subTest(forgery=label):
                self.refused(route, mutate, code)
        # Edition 3 is read as "quick solo" alone (the judgment-first list only decides what a NEW route is sealed
        # under): an edition-3 seal handed to a listed owner follows edition 3's own rule and verifies. Another
        # capability is still a forgery, now refused by the sealed recipe rather than by the scope.
        hand_attached = copy.deepcopy(default)
        hand_attached.update(capability_mode="debug")
        R.verify_route(self.reseal(hand_attached), R.ROOT)
        other_capability = copy.deepcopy(default)
        other_capability.update(capability="audit", capability_mode="default")
        with self.assertRaisesRegex(ValueError, "differ from the sealed recipe"):
            R.verify_route(self.reseal(other_capability), R.ROOT)

    def test_edition_two_continuation_drops_cut_frame_keys_and_keeps_edition_grade_and_source(self):
        fixture = F.TestContinuation()
        fixture.setUp()
        try:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                gate = self.args()["tracked_gate_evidence"]
                cwd = fixture._source_fixture()
                for options, profile, source_kind in (({}, "balanced", "product-default"),
                                                      ({"profile": "deep"}, "deep", "explicit")):
                    with self.subTest(options=options):
                        source = R.compile_route(
                            "autopilot-code", "dev", "quick", cwd, root / "artifacts", predicates=[],
                            transport=None, inline_reason=None, tracking="tracked", tracked_gate_evidence=gate,
                            registered_headless_evidence=self.registered_headless(), **options)
                        self.assertEqual([n["id"] for n in source["nodes"]],
                                         ["frame", "frame-alternative", "one-shot"])
                        self.assertEqual(source["profile_selection_contract_version"], 3)
                        source["runtime_lineage"] = {"runtime": "codex", "thread_id": "thread-source",
                            "node_turn_ids": {n["id"]: "turn-" + n["id"] for n in source["nodes"]}}
                        self.reseal(source)
                        if options:  # the frame legs are in the input maps, so cutting them must prune the keys
                            self.assertEqual(set(source["explicit_profiles"]),
                                             {"frame", "frame-alternative", "one-shot", "__owner__"})
                        fixture._complete_prefix(source, "one-shot", root / "evidence" / source_kind)
                        continuation = fixture._build(source, resume_from_node="one-shot",
                            requested_boundary="one-shot", reason="fixture retry")
                        self.assertEqual([n["id"] for n in continuation["nodes"]], ["one-shot"])
                        R.verify_route(continuation, source["cwd"])
                        self.assertEqual(continuation["profile_selection_contract_version"], 3)
                        self.assertEqual(continuation["owner_model_profile"], profile)
                        self.assertEqual(continuation["owner_profile_selection"]["source"], source_kind)
                        self.assertEqual(self.one_shot(continuation)["profile_selection"],
                                         source["owner_profile_selection"])
                        for key in ("profile_demands", "explicit_profiles"):
                            self.assertEqual(set(continuation[key]) - {"one-shot", "__owner__"}, set())
                            self.assertEqual(continuation[key],
                                {k: v for k, v in source[key].items() if k in ("one-shot", "__owner__")})
        finally:
            fixture.doCleanups()


class FrameLegsTopByDefault(unittest.TestCase):
    """Both frame legs are `top` by default on every shape and owner profile; an explicit
    profile, a node-specific explicit profile and a pin still win; `direct` has no frame."""

    args = F.TestRoute.args
    registered_headless = F.TestRoute.registered_headless
    dispatch = F.TestRoute.dispatch
    nested = F.TestRoute.nested
    FRAMES = ("frame", "frame-alternative")

    def quick(self, **kw):
        return R.compile_route(**self.args(predicates=[], transport=None, inline_reason=None,
            registered_headless_evidence=self.registered_headless(), **kw))

    def staged(self, **kw):
        return R.compile_route(**self.args(requested_intensity="standard", predicates=[],
            signals=["shared-contract"], transport="headless", inline_reason=None,
            dispatch_evidence=self.dispatch(self.nested()), **kw))

    def frames(self, route):
        return {n["id"]: n for n in route["nodes"] if n["id"] in self.FRAMES}

    def test_every_owner_profile_and_both_shapes_seal_two_top_legs_with_their_own_selection(self):
        for shape in (self.quick, self.staged):
            for judgment, scope, owner in (("predetermined", "short-local", "light"),
                                           ("important", "short-local", "balanced-deep"),
                                           ("difficult-uncertain", "short-local", "deep")):
                with self.subTest(shape=shape.__name__, owner=owner):
                    route = shape(profile_demands={"__owner__": demand(judgment, scope)})
                    self.assertEqual(route["owner_model_profile"], owner)
                    frames = self.frames(route)
                    self.assertEqual(set(frames), set(self.FRAMES))
                    for node in frames.values():
                        self.assertEqual(node["model_profile"], "top")
                        self.assertEqual(node["profile_selection"]["resolved_profile"], "top")
                        self.assertEqual(node["profile_selection"]["source"], "explicit")
                        self.assertIsNotNone(node["profile_demand"])
                    R.verify_route(route, R.ROOT)

    def test_no_owner_demand_uses_the_frame_shape_demand_on_both_legs(self):
        for shape in (self.quick, self.staged):
            with self.subTest(shape=shape.__name__):
                for node in self.frames(shape()).values():
                    self.assertEqual(node["model_profile"], "top")
                    self.assertEqual(node["profile_demand"], R.PROFILE.FRAME_ANCHOR_SHAPE_DEMAND)

    def test_an_explicit_profile_reaches_both_frame_legs_as_before(self):
        for shape in (self.quick, self.staged):
            with self.subTest(shape=shape.__name__):
                route = shape(profile="light")
                self.assertEqual({n["model_profile"] for n in route["nodes"]}, {"light"})
                R.verify_route(route, R.ROOT)

    def test_a_node_specific_explicit_profile_beats_the_default_on_that_leg_only(self):
        route = self.staged(explicit_profiles={"frame-alternative": "balanced"})
        frames = self.frames(route)
        self.assertEqual(frames["frame-alternative"]["model_profile"], "balanced")
        self.assertEqual(frames["frame"]["model_profile"], "top")
        R.verify_route(route, R.ROOT)

    def test_the_two_top_frame_legs_are_separate_launches_never_a_batch_group(self):
        for shape in (self.quick, self.staged):
            with self.subTest(shape=shape.__name__):
                route = shape()
                frames = self.frames(route)
                self.assertEqual(sum(1 for n in route["nodes"] if n["model_profile"] == "top"
                                     and n["id"] in self.FRAMES), 2)
                grouped = {nid for group in route.get("parallel_groups", []) for nid in group.get("nodes", [])}
                self.assertFalse(set(frames) & grouped)
                # the batch contract still admits one `top` leg only; it never sees the pair
                import replica_batch_contract
                self.assertEqual(replica_batch_contract.MAX_TOP_LEGS, 1)


class TopExceptionRoute(unittest.TestCase):
    """The `top` exception profile at the route layer, on real routes: the same
    compile -> verify_route -> compose -> verify_route round trip the portable
    profiles take (review R1 M2), for both shapes that can carry an owner."""

    args = F.TestRoute.args
    registered_headless = F.TestRoute.registered_headless
    dispatch = F.TestRoute.dispatch
    nested = F.TestRoute.nested
    TOP = {"__owner__": "top"}

    def test_owner_demand_replaces_default_for_quick_and_standard(self):
        for judgment, scope, profile in (("predetermined", "short-local", "light"),
                ("predetermined", "extended-multistep", "balanced"),
                ("important", "short-local", "balanced-deep"),
                ("difficult-uncertain", "short-local", "deep")):
            for compile_route in (self.quick, self.staged):
                for explicit in ({}, {"__owner__": profile}):
                    with self.subTest(profile=profile, shape=compile_route.__name__, explicit=explicit):
                        route = compile_route(profile_demands={"__owner__": demand(judgment, scope)},
                                              explicit_profiles=explicit)
                        self.assertEqual(route["owner_model_profile"], profile)
                        R.verify_route(route, R.ROOT)
                        for node in route["nodes"]:
                            if node["id"] == "one-shot":
                                self.assertEqual(node["model_profile"], profile)
                        if profile == "light":
                            self.assertEqual({n["model_profile"] for n in route["nodes"]
                                              if n["unit"] == "plan/frame"}, {"top"})

    def test_light_compose_owner_and_semantic_stages_round_trip(self):
        for shape, graph in (("solo", None), ("staged", "plan,plan-check,test,report")):
            route = R.compose_route(capability="autopilot-code", capability_mode="dev", shape=shape,
                graph=graph, slug="light-owner", cwd=R.ROOT, artifact_root=R.ROOT,
                spec_read="fixture", registered_headless_evidence=self.registered_headless(),
                dispatch_evidence=self.dispatch(self.nested()),
                profile_demands={"__owner__": demand()}, explicit_profiles={"__owner__": "light"},
                unassigned=True)
            self.assertEqual(route["owner_model_profile"], "light")
            R.verify_route(route, R.ROOT)
        route = self.staged(capability="autopilot-spec", capability_mode="app",
            profile_demands={"__owner__": demand(), "prd-transaction": demand()},
            explicit_profiles={"__owner__": "light", "prd-transaction": "light"})
        R.verify_route(route, R.ROOT)

    def test_one_profile_option_carries_explicit_light_without_demand_files(self):
        for shape, graph in (("solo", None), ("staged", "frame,frame-alternative,test,report"),
                             ("staged", "test,report")):
            route = R.compose_route(capability="autopilot-code", capability_mode="dev", shape=shape,
                graph=graph, slug="explicit-light", cwd=R.ROOT, artifact_root=R.ROOT,
                spec_read="fixture", registered_headless_evidence=self.registered_headless(),
                dispatch_evidence=self.dispatch(self.nested()), profile="light", unassigned=True)
            self.assertEqual(route["owner_model_profile"], "light")
            self.assertEqual({n["model_profile"] for n in route["nodes"]}, {"light"})
            self.assertEqual(route["owner_profile_selection"]["source"], "explicit")
            R.verify_route(route, R.ROOT)
            self.assertNotIn("plan-check", {n["id"] for n in route["nodes"]})

    def test_owner_default_drift_and_quick_dual_selection_are_refused(self):
        route = self.staged()
        route["owner_model_profile"] = "light"
        route["owner_profile_selection"] = P.resolve_profile_demand(
            None, explicit_profile="light", legacy=True, existing_versioned_stage=True)
        route["route_hash"] = R.route_hash(route)
        route["route_id"] = "rt-" + route["route_hash"].split(":")[1][:16]
        with self.assertRaises(ValueError):
            R.verify_route(route, R.ROOT)
        with self.assertRaisesRegex(ValueError, "owner-node-profile-selection-conflict"):
            self.quick(profile_demands={"__owner__": demand(), "one-shot": demand("important")},
                       explicit_profiles={"one-shot": "balanced-deep"})

    def test_inline_demand_does_not_invent_an_owner_or_break_verification(self):
        route = R.compose_route(capability="autopilot-code", capability_mode="dev", shape="direct",
            graph=None, slug="inline-demand", cwd=R.ROOT, artifact_root=R.ROOT, spec_read="fixture",
            profile_demands={"__owner__": demand("important")}, unassigned=True)
        self.assertIsNone(route["owner_model_profile"])
        R.verify_route(route, R.ROOT)

    def owner_demand(self, judgment="difficult-uncertain"):
        return {"__owner__": demand(judgment)}

    def quick(self, **kw):
        return R.compile_route(**self.args(predicates=[], transport=None, inline_reason=None,
            registered_headless_evidence=self.registered_headless(), **kw))

    def staged(self, **kw):
        return R.compile_route(**self.args(requested_intensity="standard", predicates=[],
            signals=["shared-contract"], transport="headless", inline_reason=None,
            dispatch_evidence=self.dispatch(self.nested()), **kw))

    def assert_top_owner(self, route):
        self.assertEqual(route["owner_model_profile"], "top")
        selection = route["owner_profile_selection"]
        self.assertEqual((selection["source"], selection["resolved_profile"], selection["reason"]),
                         ("explicit", "top", "explicit-top-exception"))
        R.verify_route(route, R.ROOT)

    def test_quick_route_seals_top_on_owner_and_node_and_verifies(self):
        route = self.quick(profile_demands=self.owner_demand(), explicit_profiles=self.TOP)
        self.assert_top_owner(route)
        node = next(n for n in route["nodes"] if n["id"] == "one-shot")
        self.assertEqual(node["model_profile"], "top")
        self.assertEqual(node["profile_selection"], route["owner_profile_selection"])
        # A plain quick code maker now starts from the product default.
        plain = self.quick()
        self.assertEqual(plain["owner_model_profile"], "balanced")
        self.assertEqual(next(n for n in plain["nodes"] if n["id"] == "one-shot")["model_profile"], "balanced")
        R.verify_route(plain, R.ROOT)
        # a route that claims top for the owner but not the node is refused by verify
        forged = json.loads(json.dumps(route))
        next(n for n in forged["nodes"] if n["id"] == "one-shot")["model_profile"] = "balanced-deep"
        forged["route_hash"] = R.route_hash(forged)  # re-sealed, so the hash check is not what refuses
        forged["route_id"] = "rt-" + forged["route_hash"].split(":", 1)[1][:16]
        # the profile-contract check (selection vs node) is muted so the
        # owner-node equality check is the one under test (review R2 M1)
        with patch_split(R, "_verify_profile_contract"), \
             self.assertRaisesRegex(ValueError, "owner node one-shot profile differs from owner_model_profile"):
            R.verify_route(forged, R.ROOT)

    def test_staged_route_seals_top_on_the_owner_only_and_verifies(self):
        route = self.staged(profile_demands=self.owner_demand("important"), explicit_profiles=self.TOP)
        self.assert_top_owner(route)
        # The invariant is that a `top` OWNER does not spread `top` onto the
        # recipe's stage nodes. The frame anchor is the one deliberate
        # exception and is not an instance of that spreading at all: both frame
        # legs are `top` by the frame tier ladder, whatever the owner's profile.
        # Everything else must still be off `top`.
        self.assertNotIn("top", {n["model_profile"] for n in route["nodes"]
                                 if n["id"] not in {"frame", "frame-alternative"}})
        plain = self.staged()
        self.assertEqual(plain["owner_model_profile"], "deep")
        R.verify_route(plain, R.ROOT)
        # Proof the frame legs' `top` comes from the ladder and not from the
        # owner: a plain staged route asked for no `top` anywhere, its owner is
        # `deep`, and both frame legs are `top` regardless.
        by_id = {n["id"]: n for n in plain["nodes"]}
        self.assertEqual(by_id["frame"]["model_profile"], "top")
        self.assertEqual(by_id["frame-alternative"]["model_profile"], "top")
        self.assertNotIn("top", {n["model_profile"] for n in plain["nodes"]
                                 if n["id"] not in {"frame", "frame-alternative"}})

    def test_a_recipe_with_depth_one_stage_nodes_keeps_them_off_top(self):
        # Review R2 B1: autopilot-spec's `prd-transaction` (and refine's
        # `transaction`, apply's `handback`, ...) are depth-1 `_kernel/owner`
        # STAGE nodes, not the owner. A `top` owner must not spread onto
        # them, and the route must still verify.
        for capability, mode, stage in (("autopilot-spec", "app", "prd-transaction"),
                                        ("autopilot-refine", "default", "transaction"),
                                        ("autopilot-apply", "default", "handback")):
            with self.subTest(capability=capability):
                route = self.staged(capability=capability, capability_mode=mode,
                                    profile_demands=self.owner_demand(), explicit_profiles=self.TOP)
                self.assert_top_owner(route)
                node = next(n for n in route["nodes"] if n["id"] == stage)
                self.assertEqual((node["dispatch_depth"], node["unit"]), (1, "_kernel/owner"))
                plain = self.staged(capability=capability, capability_mode=mode)
                self.assertEqual(node["model_profile"],
                                 next(n for n in plain["nodes"] if n["id"] == stage)["model_profile"])
                self.assertNotEqual(node["model_profile"], "top")

    def test_compose_takes_the_same_round_trip(self):
        composed = R.compose_route(capability="autopilot-code", capability_mode="dev", shape="solo",
            graph=None, slug="top-solo", cwd=R.ROOT, artifact_root=R.ROOT, spec_read="fixture",
            profile_demands=self.owner_demand(), explicit_profiles=self.TOP,
            registered_headless_evidence=self.registered_headless(), unassigned=True)
        self.assert_top_owner(composed)
        self.assertEqual(next(n for n in composed["nodes"] if n["id"] == "one-shot")["model_profile"], "top")
        with self.assertRaises(ValueError) as refused:
            R.compose_route(capability="autopilot-code", capability_mode="dev", shape="direct",
                graph=None, slug="top-direct", cwd=R.ROOT, artifact_root=R.ROOT, spec_read="fixture",
                profile_demands=self.owner_demand(), explicit_profiles=self.TOP, unassigned=True)
        self.assertEqual(str(refused.exception), "owner-profile-top-requires-owner")

    def test_the_owner_selector_reads_top_from_a_real_route_file(self):
        route = self.quick(profile_demands=self.owner_demand(), explicit_profiles=self.TOP)
        O = load("owner_under_test", "dispatch-owner.py")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "route.json"
            path.write_text(json.dumps(route), encoding="utf-8")
            # the fixture route carries no slug; an explicit flag wins and the route fills the rest
            _, values, forwarded, _, derived = O._parse(["--start", "--route-evidence", str(path),
                                                        "--slug", "top-review", "--prompt-file", "/p.md"])
        self.assertEqual(values["--model-profile"], "top")
        self.assertEqual(values["--intensity"], "quick")
        self.assertIn("--model-profile", derived)
        self.assertEqual(forwarded[forwarded.index("--model-profile") + 1], "top")

    def test_explicit_top_is_accepted_for_the_owner_only(self):
        nodes = [{"id": "execute", "kind": "pipeline-stage", "dispatch_depth": 2, "model_profile": "light"}]
        demands = {"__owner__": demand("important"), "execute": demand("important")}
        _, explicit = R._profile_input_maps(nodes, demands, self.TOP)
        self.assertEqual(explicit, self.TOP)
        with self.assertRaises(ValueError) as refused:
            R._profile_input_maps(nodes, demands, {"execute": "top"})
        # no intensity known (or one below strong): the refusal says who may hold top and from where
        self.assertTrue(str(refused.exception).startswith("profile-explicit-top-owner-only:execute: "))
        self.assertIn("can take `top` at any intensity", str(refused.exception))
        self.assertIn("needs strong or higher", str(refused.exception))
        self.assertIn("this route is of unknown intensity", str(refused.exception))
        route = self.staged(profile_demands=self.owner_demand("predetermined"), explicit_profiles=self.TOP)
        self.assertEqual(route["owner_model_profile"], "top")
        R.verify_route(route, R.ROOT)
        with self.assertRaisesRegex(ValueError, "profile-explicit-input-invalid:__owner__"):
            R._profile_input_maps(nodes, demands, {"__owner__": "summit"})


# One row per recipe and mode: what a quick solo owner starts at when nothing says the work is easy or hard.
# Written out here, not read from the compiler: `balanced`, except the owners whose own artifact is the judgment.
QUICK_OWNER_ROWS = (
    ("autopilot-apply", "default", "balanced"),
    ("autopilot-code", "dev", "balanced"),
    ("autopilot-code", "debug", "balanced-deep"),
    ("autopilot-code", "audit", "balanced-deep"),
    ("autopilot-design", "default", "balanced"),
    ("autopilot-design", "media", "balanced"),
    ("autopilot-draft", "doc", "balanced"),
    ("autopilot-draft", "paper", "balanced"),
    ("autopilot-draft", "presentation", "balanced"),
    ("autopilot-lab", "setup", "balanced"),
    ("autopilot-lab", "eval", "balanced"),
    ("autopilot-refine", "default", "balanced"),
    ("autopilot-research", "academic", "balanced-deep"),
    ("autopilot-research", "market", "balanced-deep"),
    ("autopilot-research", "technology", "balanced-deep"),
    ("autopilot-ship", "default", "balanced"),
    ("autopilot-ship", "package", "balanced"),
    ("autopilot-spec", "api", "balanced-deep"),
    ("autopilot-spec", "app", "balanced-deep"),
    ("autopilot-spec", "cli", "balanced-deep"),
    ("autopilot-spec", "library", "balanced-deep"),
    ("autopilot-spec", "research", "balanced-deep"),
    ("autopilot-spec", "update", "balanced-deep"),
    ("analyze-project", "code", "balanced"),
    ("analyze-project", "doc", "balanced"),
    ("analyze-project", "paper", "balanced"),
    ("analyze-user", "init", "balanced"),
    ("analyze-user", "update", "balanced"),
    ("audit", "default", "balanced-deep"),
)
EASY, IMPORTANT, HARD = (demand(), demand("important"), demand("difficult-uncertain"))


class QuickOwnerDefaultByRecipe(unittest.TestCase):
    """Every recipe's quick solo owner: explicit choice, then a received demand, then the product default."""

    setUp = F.TestRoute.setUp
    _restore_agent_home = F.TestRoute._restore_agent_home
    args = F.TestRoute.args
    dispatch = F.TestRoute.dispatch
    nested = F.TestRoute.nested
    registered_headless = F.TestRoute.registered_headless

    def compose(self, capability, mode, **kwargs):
        options = dict(capability=capability, capability_mode=mode, shape="solo", graph=None, slug="quick-owner",
                       cwd=ROOT, artifact_root=self._tmp_home.name, spec_read="fixture", unassigned=True,
                       registered_headless_evidence=self.registered_headless(),
                       dispatch_evidence=self.dispatch(self.nested()))
        return R.compose_route(**(options | kwargs))

    def staged(self, capability, mode, intensity):
        return R.compile_route(**self.args(
            capability=capability, capability_mode=mode, requested_intensity=intensity, predicates=[],
            transport="headless", inline_reason=None,
            dispatch_evidence=self.dispatch(self.nested()), registered_headless_evidence=self.registered_headless()))

    def sealed(self, route):
        """Seal a route again after a test edited it; the hash check is never what must refuse it."""
        route["route_hash"] = R.route_hash(route)
        route["route_id"] = "rt-" + route["route_hash"].split(":", 1)[1][:16]
        return route

    def test_the_table_names_every_recipe_and_mode_once(self):
        registry = R.TOPO.load_registry()
        declared = {(row["capability"], mode) for row in registry["recipes"]
                    if row["capability"] not in R.TOPO.COMPILER_INTERNAL_CAPABILITIES
                    and row["capability"] != R.TOPO.UNIT_CAPABILITY for mode in row["modes"]}
        self.assertEqual([row[:2] for row in QUICK_OWNER_ROWS], sorted({row[:2] for row in QUICK_OWNER_ROWS},
                         key=[row[:2] for row in QUICK_OWNER_ROWS].index))
        self.assertEqual({row[:2] for row in QUICK_OWNER_ROWS}, declared)
        self.assertEqual(len(declared), len(QUICK_OWNER_ROWS))

    def test_every_recipe_by_difficulty_pin_and_old_seals(self):
        for capability, mode, default in QUICK_OWNER_ROWS:
            shared = default == "balanced"
            edition, source = (3, "product-default") if shared else (1, "legacy")
            cases = [
                ("none", {}, default, source),
                ("local", {"profile_demands": {"__owner__": EASY}}, "light", "matrix"),
                ("important", {"profile_demands": {"__owner__": IMPORTANT}}, "balanced-deep", "matrix"),
                ("difficult", {"profile_demands": {"__owner__": HARD}}, "deep", "matrix"),
                ("explicit", {"profile": "deep"}, "deep", "explicit"),
                ("explicit beats demand", {"profile": "light", "profile_demands": {"__owner__": HARD}},
                 "light", "explicit"),
            ]
            for label, options, profile, selected_from in cases:
                with self.subTest(recipe=capability, mode=mode, case=label):
                    route = self.compose(capability, mode, **options)
                    node = next(n for n in route["nodes"] if n["id"] == "one-shot")
                    self.assertEqual((route["owner_model_profile"], node["model_profile"]), (profile, profile))
                    self.assertEqual(route["owner_profile_selection"]["resolved_profile"], profile)
                    if label == "none":
                        self.assertEqual(route["profile_selection_contract_version"], edition)
                        self.assertEqual(route["owner_profile_selection"]["source"], source)
                        if shared:
                            self.assertEqual((route["owner_profile_selection"]["judgment_floor"],
                                              route["owner_profile_selection"]["reason"]),
                                             ("unknown", "no-difficulty-evidence"))
                    elif shared:
                        self.assertEqual(route["owner_profile_selection"]["source"], selected_from)
                    R.verify_route(route, ROOT)
            with self.subTest(recipe=capability, mode=mode, case="pin"):
                route = self.compose(capability, mode, profile_demands={"__owner__": EASY},
                                     selection_pins={"owner": {"harness": "codex", "model": "fixture-model",
                                                               "effort": "high"}})
                R.verify_route(route, ROOT)
                with tempfile.TemporaryDirectory() as td:
                    path = Path(td) / "route.json"
                    path.write_text(json.dumps(route), encoding="utf-8")
                    pin = P.route_selection_pin(path, adapter="codex", worker_type="owner")
                self.assertEqual((route["owner_model_profile"], pin["status"], pin["model"]),
                                 ("light", "applied", "fixture-model"))

    def test_old_seals_are_read_under_their_own_edition(self):
        for capability, mode, default in QUICK_OWNER_ROWS:
            shared = default == "balanced"
            with patch_split(R, "_quick_owner_profile", return_value=False):
                edition_one = self.compose(capability, mode)
                edition_one_demand = self.compose(capability, mode, profile_demands={"__owner__": EASY})
            with self.subTest(recipe=capability, mode=mode, edition=1):
                for old, profile in ((edition_one, "balanced-deep"), (edition_one_demand, "light")):
                    self.assertEqual((old["profile_selection_contract_version"], old["owner_model_profile"]), (1, profile))
                    original = R.canonical(old)
                    self.assertTrue(R.verify_route(old, ROOT)["_registry_current"])
                    continuation = R.build_continuation_route(
                        old, resume_from_node="one-shot", requested_boundary="one-shot",
                        reason="fixture retry", artifact_root=old["artifact_root"])
                    for key in ("profile_selection_contract_version", "owner_model_profile", "owner_profile_selection"):
                        self.assertEqual(continuation[key], old[key])
                    R.verify_route(continuation, ROOT)
                    self.assertEqual(R.canonical(old), original)
                # a seal of edition 1 is never read as the product default
                forged = copy.deepcopy(edition_one)
                forged["profile_selection_contract_version"] = 3
                with self.assertRaises(ValueError):
                    R.verify_route(self.sealed(forged), ROOT)
            with self.subTest(recipe=capability, mode=mode, edition=2):
                with mock.patch.object(P, "QUICK_OWNER_PROFILE_CONTRACT", 2):
                    edition_two = self.compose(capability, mode)
                code_dev = (capability, mode) == ("autopilot-code", "dev")
                self.assertEqual(edition_two["profile_selection_contract_version"], 2 if shared else 1)
                if code_dev:
                    R.verify_route(edition_two, ROOT)
                elif shared:  # edition 2 never covered this recipe: its seal here is a forgery
                    with self.assertRaisesRegex(ValueError, "^profile-selection-version-unsupported$"):
                        R.verify_route(edition_two, ROOT)

    def test_a_later_judgment_list_never_refuses_a_route_already_open_under_edition_three(self):
        # The judgment-first list is read only when a NEW route is sealed. Verify, a continuation and a retry
        # read edition 3 as "quick solo", so a pair added to the list after install cannot make them refuse.
        # v4.84.3/4 sealed every research and spec quick route at `balanced`; they stay open under today's list.
        pairs = [(c, m) for c, m, default in QUICK_OWNER_ROWS
                 if c in ("autopilot-research", "autopilot-spec")] + [("autopilot-apply", "default")]
        with mock.patch.object(NODES, "JUDGMENT_FIRST_OWNERS", frozenset()):  # the list as v4.84.3/4 held it
            opened = {pair: [self.compose(*pair), self.compose(*pair, profile_demands={"__owner__": EASY})]
                      for pair in pairs}
        for pair, routes in opened.items():
            self.assertEqual([r["profile_selection_contract_version"] for r in routes], [3, 3], pair)
            self.assertEqual(routes[0]["owner_model_profile"], "balanced", pair)
        academic = ("autopilot-research", "academic")
        grown = NODES.JUDGMENT_FIRST_OWNERS | {("autopilot-apply", "default")}
        with mock.patch.object(NODES, "JUDGMENT_FIRST_OWNERS", grown):
            for pair, routes in opened.items():
                for route in routes:
                    with self.subTest(recipe=pair, grade=route["owner_model_profile"]):
                        R.verify_route(copy.deepcopy(route), ROOT)
                        continuation = R.build_continuation_route(
                            copy.deepcopy(route), resume_from_node="one-shot", requested_boundary="one-shot",
                            reason="fixture retry", artifact_root=route["artifact_root"])
                        self.assertEqual(continuation["profile_selection_contract_version"], 3)
                        R.verify_route(continuation, ROOT)
            # a route sealed NOW on a listed pair is a judgment owner: edition 1, the recipe's grade
            for pair in (academic, ("autopilot-apply", "default")):
                fresh = self.compose(*pair)
                self.assertEqual((fresh["profile_selection_contract_version"], fresh["owner_model_profile"]),
                                 (1, "balanced-deep"), pair)
        debug = self.compose("autopilot-code", "debug")
        self.assertEqual((debug["profile_selection_contract_version"], debug["owner_model_profile"]),
                         (1, "balanced-deep"))
        # and the other way: an edition-3 seal on a pair the list holds today is read by edition 3's own rule
        with mock.patch.object(NODES, "JUDGMENT_FIRST_OWNERS", frozenset()):
            by_hand = self.compose("autopilot-code", "debug")
        self.assertEqual((by_hand["profile_selection_contract_version"], by_hand["owner_model_profile"]),
                         (3, "balanced"))
        R.verify_route(by_hand, ROOT)

    def test_review_and_test_slots_and_the_staged_owner_keep_their_defaults(self):
        registry = R.TOPO.load_registry()
        for recipe in registry["recipes"]:
            capability = recipe["capability"]
            if capability in R.TOPO.COMPILER_INTERNAL_CAPABILITIES or capability == R.TOPO.UNIT_CAPABILITY:
                continue
            declared = {n["id"]: n["model_profile"] for n in recipe["standard_plus"]["nodes"] if "model_profile" in n}
            for mode in recipe["modes"]:
                for intensity in ("standard",):
                    with self.subTest(recipe=capability, mode=mode, intensity=intensity):
                        route = self.staged(capability, mode, intensity)
                        self.assertEqual(route["owner_model_profile"], "deep")
                        self.assertNotIn(route["profile_selection_contract_version"], (2, 3))
                        for node in route["nodes"]:
                            if node["id"] in declared and node.get("dispatch_depth") == 2:
                                self.assertEqual(node["model_profile"], declared[node["id"]], node["id"])
        solo_review = self.compose("autopilot-code", "dev", intensity="standard")
        self.assertEqual({n["id"]: n["model_profile"] for n in solo_review["nodes"]},
                         {"impl-review": "deep", "one-shot": "balanced"})
        strong = self.compose("autopilot-code", "dev", intensity="strong", signals=["shared-contract"])
        self.assertEqual({n["id"]: n["model_profile"] for n in strong["nodes"] if n["id"] != "one-shot"}.get("test"), "light")
        self.assertTrue(all(n["model_profile"] in ("deep", "light") for n in strong["nodes"] if n["id"] != "one-shot"))

    def test_a_unit_leg_a_route_frame_and_a_resource_resume_keep_their_grade(self):
        gate = self.args()["tracked_gate_evidence"]
        unit = R.compile_route("unit", "default", "quick", ROOT, self._tmp_home.name, predicates=[], transport=None,
                               inline_reason=None, tracking="tracked", tracked_gate_evidence=gate,
                               registered_headless_evidence=self.registered_headless(), unit="general/explore")
        framed = R.compile_route("route-frame", "default", "quick", ROOT, self._tmp_home.name, predicates=[],
                                 transport=None, inline_reason=None, tracking="tracked", tracked_gate_evidence=gate,
                                 registered_headless_evidence=self.registered_headless(), shape="framed")
        resume = self.compose("autopilot-lab", "setup", graph="resume-run,run-verify", dispatch_evidence=None)
        for label, route in (("unit", unit), ("route-frame", framed), ("resource-resume", resume)):
            with self.subTest(route=label):
                self.assertEqual(route["owner_model_profile"], "balanced-deep")
                self.assertEqual(route["profile_selection_contract_version"], 1)
                if label != "route-frame":  # a quick route-frame is only a compile result: verify refuses its shape
                    R.verify_route(route, ROOT)
        # NOT the scope function: edition 3 reads "quick solo" and a resume is one. A hand-made edition-3 resume is
        # refused by the composed-node comparison (the resume's nodes carry no selection stamp and keep their grade).
        forged = copy.deepcopy(resume)
        selection = P.resolve_profile_demand(None, explicit_profile=None, legacy=True, existing_versioned_stage=True,
                                             code_one_shot_default=True)
        forged["profile_selection_contract_version"], forged["owner_model_profile"] = 3, "balanced"
        forged["owner_profile_selection"] = selection
        node = next(n for n in forged["nodes"] if n["id"] == "one-shot")
        node["model_profile"], node["profile_selection"] = "balanced", selection
        for key in ("profile_demand", "profile_explicit"):
            node.pop(key, None)
        with self.assertRaisesRegex(ValueError, "composed route nodes differ from embedded composed recipe"):
            R.verify_route(self.sealed(forged), ROOT)


if __name__ == "__main__":
    unittest.main()
