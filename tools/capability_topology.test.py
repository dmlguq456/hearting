#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import copy, hashlib, importlib.util, json, unittest
from pathlib import Path

P = Path(__file__).with_name("capability_topology.py")
S = importlib.util.spec_from_file_location("topology", P); T = importlib.util.module_from_spec(S); S.loader.exec_module(T)

# Re-baselined 2026-09-10 (frame-universal execute correction round 1): the
# non-owner-node digest (first value per entry) had drifted out of sync with
# the registry since 37f4e5a0 (SD-110, 2026-08-27) added `advance_class`/
# `commit_expected`/`continuation`/`model_required_reason`/`terminal_gate` to
# every node across the registry without a matching re-freeze; 821365b5
# (SD-99 leg_class) and e25dfd05 (continuation contract) compounded it. All
# of those are intentional, spec-backed registry-wide field additions (PRD
# ref_4d540b57cb4bab92db77ffe2abcd35ff rrev_a6ee82b6, SD-99/103/110/119), so
# this re-freeze blesses the drift rather than reverting it. `autopilot-code`,
# `autopilot-design`, `autopilot-draft`, `autopilot-refine`, `autopilot-spec`
# also changed intentionally in this cycle (two explicit frame-leg sibling
# nodes replacing the removed `frame`/`frame-contrarian` parallel group).
# 2026-09-27 SD-160: only group digests re-frozen after removing required
# cross-harness axes; node fields, width, persona and budget remain unchanged.
# 2026-09-30 report-format-bootstrap: only node digests of the four reader-facing report nodes
# (code report, design handoff, draft finalize, lab report) re-frozen for role `deep editor` +
# `balanced-deep`; group digests and every other node field are unchanged.
# 2026-10-02 entry approvals: only refine review's declared preview output changes;
# all other node fields and parallel group digests remain at their pinned values.
# 2026-10-25 flat design cycle-local outputs: only the autopilot-design node census is re-frozen;
# the declared design parallel-group digest is unchanged.
# 2026-10-25 route-local spec authoring: only the code execute node's spec/**
# scope and artifact-order-prechecked declaration change its node census.
# 2026-10-26 audit report authoring: only the audit report node's default unit
# (`editorial/polish` -> `editorial/report`) re-freezes the audit node census.
# 2026-11-06 project documents: only draft production/finalize target scopes change;
# all parallel-group fields and other capability node digests remain pinned.
PRESERVED_FULL_FIELD_DIGESTS = {
    # Added with the compiler-internal framed recipe (v3.0 part 3): two `top` frame legs and the
    # model-less runtime terminal. No other entry moves.
    ('route-frame', ('default',)): (
        "44e1486d40c78fe62c4f5475ad239ed9af3cbeef8ffb5414c3fa92a878811606",
        "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945",
    ),
    ('analyze-project', ('code', 'doc', 'paper')): (
        "75b8d6819bd9c94e787225b3c9673901037f95e9d7a80bd4fd774a0a4fdc7214",
        "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945",
    ),
    ('analyze-user', ('init', 'update')): (
        "febf008be6c7daf94f64eb4ffd8dbcad754cf27f1439d8f3f95f159af20c37f2",
        "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945",
    ),
    ('audit', ('default',)): (
        "c74333f3c0ee7b5a6ca929a15027d71f16bc54d1aa84eb0a47840925990fc365",
        "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945",
    ),
    # Routing piece 11 (writing half): the apply node runs editorial/write (was dev/refactor).
    ("autopilot-apply", ('default',)): (
        "a4bd104ec88edb946d93712b6342d64892f45635e51dccaa4a2d2d385a746896",
        "a9b802f929cb1efdf839e4bae6f9f7c03bad3466d6193b9ff23d22a4ba9faaa9",
    ),
    # 2026-12-02 code's `debug` and `audit` folded into `dev`: only the key's mode list moves.
    ("autopilot-code", ('dev',)): (
        "f2860df23ae5f7d983d261d8dbdd8367df32499c428421bdf869f28a466c632e",
        "c04f23733b6f6ad650d53b8997143b735c771631b5eaa8fb8679bb2f38555cbc",
    ),
    ("autopilot-design", ('default', 'media')): (
        "ada624f2f8ce6303a9be8e064525353a7a3099037494118552b16868af067389",
        "535ac7afb655d7d8040841733ed2b46bb7cb7d467279b7ed83cf34496659fca5",
    ),
    # Routing piece 11 (writing half): draft-production runs editorial/write (was research/research-survey).
    ("autopilot-draft", ('doc', 'paper', 'presentation')): (
        "4a0ae305c9cce4c3311535d945a8751833269952d81c81e3968898aeefbef522",
        "e51f3d86b5ead6ac1573610fe55fb0994de2b86658fb1ef09a6c227bc487b0cb",
    ),
    ("autopilot-lab", ('setup',)): (
        "63cc4cc283c09fce7abf3831d9de80209602bb489cbd7549871b3d2efeffda8d",
        "d06d03e9406c69a6d152d7c828ae6f271f5a3bf6588790d6d7b9d8509b7df964",
    ),
    ("autopilot-lab", ('eval',)): (
        "57a8d1b68a185d2c68aa2a67fd1a11ea0e928017b7cd30018c9ebb5edc544eb8",
        "0a81c46ba217f0b843cf8f2b2386c8fe1412c0029f59b3c112f13b1f7e19edda",
    ),
    # The base recipe retains the legacy preview gate; scoped new compiles
    # remove its wait and the review now produces the actual report preview.
    ("autopilot-refine", ('default',)): (
        "719b9c8854a41f7494a6fc3a6ed6e2bed2bff2367dbad37bf958d52345af03ec",
        "e3ccd3e7ac35fe27b3fa77ae5a9744d8dbee11c8ccf223a1c258aaaf905d889d",
    ),
    ("autopilot-research", ('academic', 'market', 'technology')): (
        "8b9ddb8934f860c3ecd1cc53cbd25435e4516b82b2b2f5a0de5c40f45032a0b2",
        "200eacddabdd14d82ffc0da1233434eb9d78ed3a64a0f9ee3f925523559543e9",
    ),
    ("autopilot-ship", ('default',)): (
        "a7fa4c8b7b23ed061370cb4f3d998dbe1e5ff8a1eb841aa4057d2e2771222e65",
        "228bb08fccc6ebc2dd7ab6dc77e9714c52cb8d7f12b0a283e61cac3613532f5e",
    ),
    ("autopilot-ship", ('package',)): (
        "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945",
        "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945",
    ),
    ("autopilot-spec", ('api', 'app', 'cli', 'library', 'research', 'update')): (
        "75c2f90d642e06e0de837d66e96b250218937c14b4fdea590811ba6ab6dd4226",
        "e70da359341bbe7261db03b9d4c9bbeebb72f7ce46dd4ed7c8e05174eb76cf4d",
    ),
}


def full_field_digest(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


class TestTopology(unittest.TestCase):
    def setUp(self): self.r = T.load_registry()
    def test_exact_coverage_and_digest(self):
        result = T.validate_registry(self.r); self.assertEqual((14, 29), (result["capabilities"], result["recipes"])); self.assertEqual(T.registry_digest(self.r), T.registry_digest(json.loads(json.dumps(self.r, sort_keys=True))))
    def test_missing_coverage(self):
        r=copy.deepcopy(self.r); r["recipes"].pop(); self.assertRaises(T.TopologyError, T.validate_registry, r)
    def test_cycle(self):
        r=copy.deepcopy(self.r); n=r["recipes"][0]["standard_plus"]["nodes"]; n[0]["depends_on"]=[n[-1]["id"]]; self.assertRaisesRegex(T.TopologyError,"cycle",T.validate_registry,r)
    def test_dispatch_depth_and_resource_boundary(self):
        r=copy.deepcopy(self.r); r["recipes"][0]["standard_plus"]["nodes"][0]["dispatch_depth"]=3; self.assertRaises(T.TopologyError,T.validate_registry,r)
        r=copy.deepcopy(self.r); lab=next(x for x in r["recipes"] if x["capability"]=="autopilot-lab"); lab["standard_plus"]["nodes"][-1]["dispatch_depth"]=2; self.assertRaises(T.TopologyError,T.validate_registry,r)
    def test_every_bare_depth_key_and_wrong_max_are_rejected(self):
        for location in ("recipe","quick","standard_plus","node"):
            for key in ("depth","owner_depth","max_depth"):
                r=copy.deepcopy(self.r); recipe=r["recipes"][0]
                target={
                    "recipe":recipe,
                    "quick":recipe["quick"],
                    "standard_plus":recipe["standard_plus"],
                    "node":recipe["standard_plus"]["nodes"][0],
                }[location]
                target[key]=2
                with self.subTest(location=location,key=key):
                    self.assertRaises(T.TopologyError,T.validate_registry,r)
        r=copy.deepcopy(self.r)
        r["recipes"][0]["standard_plus"]["max_dispatch_depth"]=1
        self.assertRaisesRegex(T.TopologyError,"max_dispatch_depth",T.validate_registry,r)
    def test_namespace_vocabularies_fail_closed(self):
        r=copy.deepcopy(self.r); r["execution_surfaces"].append("mystery")
        self.assertRaisesRegex(T.TopologyError,"execution-surface",T.validate_registry,r)
        r=copy.deepcopy(self.r); r["recipes"][0]["standard_plus"]["nodes"][0]["fallback_hops"]=["mystery"]
        self.assertRaisesRegex(T.TopologyError,"fallback hops",T.validate_registry,r)
        r=copy.deepcopy(self.r)
        r["recipes"][0]["standard_plus"]["nodes"][0]["runtime_requirements"]=["mystery"]
        self.assertRaisesRegex(T.TopologyError,"runtime requirements",T.validate_registry,r)

    def test_bare_filename_output_is_checked_as_a_path(self):
        r=copy.deepcopy(self.r)
        code=next(x for x in r["recipes"] if x["capability"]=="autopilot-code")
        plan=next(n for n in code["standard_plus"]["nodes"] if n["id"]=="plan")
        plan["write_scope"]=["plan/**"]
        self.assertRaises(T.TopologyError,T.validate_registry,r)
    def test_reviewer_and_map_scopes(self):
        r=copy.deepcopy(self.r); r["recipes"][0]["standard_plus"]["nodes"][1]["write_scope"]=["source/**"]; self.assertRaises(T.TopologyError,T.validate_registry,r)
        r=copy.deepcopy(self.r); d=next(x for x in r["recipes"] if x["capability"]=="autopilot-design"); d["standard_plus"]["nodes"][0]["write_scope"]=["design/**"]; self.assertRaises(T.TopologyError,T.validate_registry,r)
    def test_concurrent_overlap(self):
        r=copy.deepcopy(self.r); d=next(x for x in r["recipes"] if x["capability"]=="autopilot-design"); critic=next(n for n in d["standard_plus"]["nodes"] if n["id"]=="critic-review"); critic["depends_on"]=[]; critic["outputs"]=["designs/04_review/verify/critic-verdict.json"]; critic["write_scope"]=["designs/04_review/verify/**"]; self.assertRaisesRegex(T.TopologyError,"overlap",T.validate_registry,r)
    def test_spec_scope_requires_owner_or_precondition(self):
        r=copy.deepcopy(self.r); code=next(x for x in r["recipes"] if x["capability"]=="autopilot-code")
        execute=next(n for n in code["standard_plus"]["nodes"] if n["id"]=="execute")
        execute["write_scope"]=["spec/**","checklist.md","dev_logs/**"]
        execute.pop("guard_preconditions",None)
        self.assertRaisesRegex(T.TopologyError,"spec write scope requires",T.validate_registry,r)
        execute["guard_preconditions"]=["artifact-order-prechecked"]
        T.validate_registry(r)
    def test_code_authoring_scope_is_limited_to_quick_and_execute(self):
        code=next(x for x in self.r["recipes"] if x["capability"]=="autopilot-code")
        self.assertIn("spec/**",code["quick"]["write_scope"])
        self.assertEqual(code["quick"]["guard_preconditions"],["artifact-order-prechecked"])
        nodes=code["standard_plus"]["nodes"]
        execute=next(n for n in nodes if n["id"]=="execute")
        self.assertIn("spec/**",execute["write_scope"])
        self.assertEqual(execute["guard_preconditions"],["artifact-order-prechecked"])
        self.assertEqual([n["id"] for n in nodes if any(
            scope=="spec" or scope.startswith("spec/") for scope in n["write_scope"])], ["execute"])
    def test_tracking_and_rollout_schema_fail_closed(self):
        r=copy.deepcopy(self.r); r["tracking_values"]=["tracked"]
        self.assertRaisesRegex(T.TopologyError,"tracking_values",T.validate_registry,r)
        r=copy.deepcopy(self.r); r["rollout"]["route_compiler"]="report-only"
        self.assertRaisesRegex(T.TopologyError,"enforced",T.validate_registry,r)
        r=copy.deepcopy(self.r); r["rollout"]["legacy_low_level_dispatch"]=True
        self.assertRaisesRegex(T.TopologyError,"retired",T.validate_registry,r)
        for legacy in (2,3,4,5,6,7,8):
            r=copy.deepcopy(self.r); r["schema_version"]=legacy
            self.assertRaisesRegex(T.TopologyError,"read-only",T.validate_registry,r)
    def test_conditional_artifact_sink_coverage(self):
        expected={
            ("autopilot-code",("dev",)):("report","report","final_report.md"),
            ("autopilot-draft",("doc","paper","presentation")):("finalize","finalize","final-artifact"),
            # The setup sink moved off the detached run: a training process exiting is
            # not a workflow completing, so the sink offer anchors on the handoff that
            # records what happens next (2026-08-04 KWS_Net_tf).
            ("autopilot-lab",("setup",)):("handoff","full-run","experiment-artifact"),
            ("autopilot-lab",("eval",)):("sync","publish","bundle-publication.json"),
            ("autopilot-refine",("default",)):("transaction","transaction","revised-artifact"),
            ("autopilot-research",("academic","market","technology")):("claim-verify","report","research-artifact"),
        }
        observed={}
        for recipe in self.r["recipes"]:
            rows=recipe.get("conditional_extensions",[])
            if not rows: continue
            self.assertEqual(len(rows),1)
            row=rows[0]; source=row["source_outputs"][0]
            observed[(recipe["capability"],tuple(recipe["modes"]))]=(
                row["after"][0],source["node"],source["output"])
            self.assertEqual(row["activation_condition"],"artifact-sink-available")
            self.assertEqual(row["extension"],"artifact-sink")
            self.assertEqual(row["on_unavailable"],"skip")
        self.assertEqual(observed,expected)
    def test_conditional_extension_validation_fails_closed(self):
        def code_recipe(registry):
            return next(x for x in registry["recipes"] if x["capability"]=="autopilot-code")
        r=copy.deepcopy(self.r); code_recipe(r)["conditional_extensions"][0]["activation_condition"]="mystery"
        self.assertRaisesRegex(T.TopologyError,"unknown activation",T.validate_registry,r)
        r=copy.deepcopy(self.r); code_recipe(r)["conditional_extensions"][0]["after"]=["execute"]
        self.assertRaisesRegex(T.TopologyError,"terminal nodes",T.validate_registry,r)
        r=copy.deepcopy(self.r); code_recipe(r)["conditional_extensions"][0]["source_outputs"][0]["output"]="missing.md"
        self.assertRaisesRegex(T.TopologyError,"not declared",T.validate_registry,r)
        r=copy.deepcopy(self.r); code_recipe(r)["conditional_extensions"][0]["extension"]="unknown-sink"
        self.assertRaisesRegex(T.TopologyError,"must target artifact-sink",T.validate_registry,r)
        r=copy.deepcopy(self.r); code_recipe(r)["conditional_extensions"][0]["on_unavailable"]="fail"
        self.assertRaisesRegex(T.TopologyError,"must be skip",T.validate_registry,r)
        r=copy.deepcopy(self.r); r["activation_conditions"]["artifact-sink-available"]["success_state"]="configured"
        self.assertRaisesRegex(T.TopologyError,"activation contract mismatch",T.validate_registry,r)
    def test_unknown_unit_ref_fails_closed(self):
        r=copy.deepcopy(self.r); r["recipes"][0]["standard_plus"]["nodes"][0]["unit"]="dev/does-not-exist"
        self.assertRaisesRegex(T.TopologyError,"unknown unit",T.validate_registry,r)
        r=copy.deepcopy(self.r); del r["recipes"][0]["standard_plus"]["nodes"][0]["unit"]
        self.assertRaisesRegex(T.TopologyError,"unit ref required",T.validate_registry,r)
    def test_kind_worker_type_mismatch(self):
        r=copy.deepcopy(self.r); verify=r["recipes"][0]["standard_plus"]["nodes"][1]
        self.assertEqual(verify["kind"],"review-worker")
        verify["unit"]="dev/backend"; verify["role"]="fast implementer"
        self.assertRaisesRegex(T.TopologyError,"incompatible",T.validate_registry,r)
    def test_node_role_must_match_unit_role(self):
        r=copy.deepcopy(self.r); r["recipes"][0]["standard_plus"]["nodes"][0]["role"]="deep maker"
        self.assertRaisesRegex(T.TopologyError,"differs from",T.validate_registry,r)
    def test_reserved_unit_pins(self):
        r=copy.deepcopy(self.r); handback=r["recipes"][0]["standard_plus"]["nodes"][2]
        self.assertEqual(handback["kind"],"capability-owner")
        handback["unit"]="qa/code-review"
        self.assertRaisesRegex(T.TopologyError,"reserved unit",T.validate_registry,r)
        r=copy.deepcopy(self.r); r["recipes"][0]["standard_plus"]["nodes"][0]["unit"]="_kernel/owner"
        self.assertRaisesRegex(T.TopologyError,"reserved unit",T.validate_registry,r)
    def test_review_worker_requires_read_only_unit(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fake=Path(td)/"qa"; fake.mkdir()
            (fake/"fake.md").write_text(
                "---\nunit: qa/fake\nrole: fast reviewer\nworker_type: review\nread_only: false\n---\nbody\n",
                encoding="utf-8")
            old=T.UNITS; T.UNITS=Path(td); T._UNIT_CACHE.clear()
            try:
                node={"id":"x","kind":"review-worker","role":"fast reviewer","unit":"qa/fake"}
                with self.assertRaisesRegex(T.TopologyError,"read_only"):
                    T._validate_unit_ref({"capability":"t"},node,self.r)
            finally:
                T.UNITS=old; T._UNIT_CACHE.clear()
    def test_parallel_group_declarations(self):
        code=next(x for x in self.r["recipes"] if x["capability"]=="autopilot-code")
        groups=code["standard_plus"]["parallel_groups"]
        # `frame` is deliberately NOT a parallel group any more. The frame
        # bootstrap layer declares its two legs as explicit sibling nodes at
        # dispatch depth 1, because a depth-1 node carrying `parallel_group` is
        # refused at launch, batch and join. The remaining three groups are
        # unchanged, and all three now start at `strong`.
        self.assertEqual([g["id"] for g in groups],["plan","impl-review","plan-check"])
        for group in groups:
            self.assertEqual(group["width_by_intensity"],{
                "strong":2,"thorough":3,"adversarial":3})
        for group in groups:
            self.assertEqual(group["join_policy"],"all")
            self.assertEqual(group["independence_axes"],["model-profile","perspective"])
            self.assertEqual(group["legs"][0]["suffix"],"anchor")
        # Framing anchors (2-way from standard) exist exactly on the generative
        # recipes whose direction is set in-pipeline; prescriptive/bounded
        # recipes keep review-only strong anchors (user directive 2026-07-24).
        # autopilot-code no longer appears here: its standard-tier framing
        # anchor WAS the `frame` group, and framing is now carried by the
        # depth-1 sibling legs instead of by a parallel group. The other four
        # generative recipes keep their in-pipeline framing anchors unchanged.
        framing={"autopilot-spec":"research","autopilot-draft":"material-strategy",
                 "autopilot-design":"refs","autopilot-research":"retrieval"}
        for recipe in self.r["recipes"]:
            anchors=recipe["standard_plus"].get("parallel_groups",[])
            standard_anchors=[a["node"] for a in anchors if a["min_intensity"]=="standard"]
            expected=framing.get(recipe["capability"])
            with self.subTest(capability=recipe["capability"],modes=recipe["modes"]):
                self.assertNotIn("replications",recipe["standard_plus"])
                self.assertEqual(standard_anchors,[expected] if expected else [])
    def test_parallel_group_validation_fails_closed(self):
        def broken(mutate,capability="autopilot-code"):
            r=copy.deepcopy(self.r)
            recipe=next(x for x in r["recipes"] if x["capability"]==capability)
            mutate(recipe["standard_plus"])
            return r
        def legacy_singular(g): g["replication"]=g.pop("parallel_groups")[2]
        def report_as_non_terminal_anchor(g):
            # "report" is the only node in this graph with no dependents, but
            # it is also `terminal: true`, and G6/AC 21 now rejects a parallel
            # group on a terminal node before this check ever runs. Strip the
            # terminal flag on this deep copy so the fixture still isolates
            # the "requires a downstream consumer" rule it targets.
            next(n for n in g["nodes"] if n["id"]=="report").pop("terminal",None)
            g["parallel_groups"][0].update(node="report")
        code_cases={
            "legacy replication keys": legacy_singular,
            "non-empty list": lambda g: g.update(parallel_groups=[]),
            "require exactly": lambda g: g["parallel_groups"][2].update(extra=True),
            "duplicate parallel group/anchor": lambda g: g["parallel_groups"].append(dict(g["parallel_groups"][0])),
            "not in graph": lambda g: g["parallel_groups"][2].update(node="missing-node"),
            "requires a downstream consumer": report_as_non_terminal_anchor,
            "requires a direct review arbiter": lambda g: g["parallel_groups"][0].update(node="test"),
            "standard\\+ tier": lambda g: g["parallel_groups"][2].update(min_intensity="quick"),
            "widths must be monotonic integers": lambda g: g["parallel_groups"][2]["width_by_intensity"].update(strong=5),
            "perspective axis required":
                lambda g: g["parallel_groups"][2].update(independence_axes=["cross-harness","model-profile"]),
        }
        for pattern,mutate in code_cases.items():
            with self.subTest(pattern=pattern):
                self.assertRaisesRegex(T.TopologyError,pattern,T.validate_registry,broken(mutate))
        # kind vocabulary: a capability-owner node can never anchor a parallel group
        r=broken(lambda g: g["parallel_groups"][0].update(node="handback"),capability="autopilot-apply")
        self.assertRaisesRegex(T.TopologyError,"review, map, or pipeline worker",
            T.validate_registry,r)
        # anchor output shape: concrete files for stage anchors, '<dir>/**' only for map anchors
        r=broken(lambda g: next(n for n in g["nodes"] if n["id"]=="plan").update(outputs=["plan/**"],write_scope=["plan/**"]))
        self.assertRaisesRegex(T.TopologyError,"concrete",T.validate_registry,r)
        r=broken(lambda g: next(n for n in g["nodes"] if n["id"]=="research").update(
            outputs=["spec/_internal/research/spec-*/**"]),capability="autopilot-spec")
        self.assertRaisesRegex(T.TopologyError,"concrete",T.validate_registry,r)
    def test_registered_nodes_reject_mini_profile(self):
        r=copy.deepcopy(self.r)
        r["recipes"][0]["standard_plus"]["nodes"][0]["model_profile"]="mini"
        self.assertRaisesRegex(T.TopologyError,"mini/unregistered",T.validate_registry,r)
    def test_leg_class_schema_rejections_single_assertion(self):
        # AC 1: six rejection cases, each a distinct single-assertion fixture.
        # The plan group is peer legs [anchor(deep), alternative(balanced-deep),
        # implementation-risk(light)] at widths [2,3,3]; fixtures that change leg
        # shape are built from those real legs so unrelated axis checks stay silent.
        def broken(mutate,capability="autopilot-code"):
            r=copy.deepcopy(self.r)
            recipe=next(x for x in r["recipes"] if x["capability"]==capability)
            mutate(recipe["standard_plus"])
            return r
        def plan_group(g):
            return next(group for group in g["parallel_groups"] if group["id"]=="plan")
        def peer_legs(g):
            return [dict(leg) for leg in plan_group(g)["legs"]]
        def aux(suffix,check="simplicity-check",profile="light"):
            return {"suffix":suffix,"perspective":f"{suffix}-check","model_profile":profile,
                    "leg_class":"auxiliary","auxiliary_check":check}
        # 1: leg_class missing
        self.assertRaisesRegex(T.TopologyError,"leg requires leg_class",
            T.validate_registry,
            broken(lambda g: plan_group(g)["legs"][1].pop("leg_class")))
        # 2: leg_class outside vocabulary
        self.assertRaisesRegex(T.TopologyError,"invalid leg_class",
            T.validate_registry,
            broken(lambda g: plan_group(g)["legs"][1].update(leg_class="scout")))
        # 3: auxiliary without auxiliary_check
        self.assertRaisesRegex(T.TopologyError,"auxiliary legs require exactly",
            T.validate_registry,
            broken(lambda g: plan_group(g).update(legs=peer_legs(g)[:2]+[
                {"suffix":"simplicity","perspective":"simplicity-check","model_profile":"light",
                 "leg_class":"auxiliary"}])))
        # 4: peer with auxiliary_check
        self.assertRaisesRegex(T.TopologyError,"peer leg must not carry auxiliary_check",
            T.validate_registry,
            broken(lambda g: plan_group(g)["legs"][1].update(auxiliary_check="simplicity-check")))
        # 5: non-light auxiliary
        self.assertRaisesRegex(T.TopologyError,"must use model_profile light",
            T.validate_registry,
            broken(lambda g: plan_group(g).update(legs=peer_legs(g)[:2]+
                [aux("simplicity",profile="balanced-deep")])))
        # 6: auxiliary before a peer
        self.assertRaisesRegex(T.TopologyError,"must not precede a peer",
            T.validate_registry,
            broken(lambda g: plan_group(g).update(legs=[aux("simplicity")]+peer_legs(g)[:2])))
        # AC 3: duplicate auxiliary_check kinds inside one group (2 peers + 2 aux
        # with the same check; adversarial width widened to 4).
        def dup_aux(g):
            group=plan_group(g)
            group.update(legs=peer_legs(g)[:2]+[aux("simplicity"),aux("edge-case",check="simplicity-check")])
            group["width_by_intensity"]["adversarial"]=4
        self.assertRaisesRegex(T.TopologyError,"auxiliary_check kinds must be unique",
            T.validate_registry,broken(dup_aux))
        # AC 4: single merged rejection when declared peers + auxiliaries exceed
        # parallel_group_max_width (2 peers + 3 auxiliaries = 5 legs).
        def over_max(g):
            plan_group(g).update(legs=peer_legs(g)[:2]+
                [aux("simplicity"),aux("edge-case"),aux("failure-mode")])
        self.assertRaisesRegex(T.TopologyError,"legs exceed parallel_group_max_width",
            T.validate_registry,broken(over_max))
    def test_auxiliary_group_width_cap_and_peer_floor(self):
        # AC 23 / D6: auxiliary-bearing groups keep declared max width <= 3 even
        # though parallel_group_max_width stays 4 at the schema level.
        def broken(mutate,capability="autopilot-code"):
            r=copy.deepcopy(self.r)
            recipe=next(x for x in r["recipes"] if x["capability"]==capability)
            mutate(recipe["standard_plus"])
            return r
        def aux(suffix,check="simplicity-check",profile="light"):
            return {"suffix":suffix,"perspective":f"{suffix}-check","model_profile":profile,
                    "leg_class":"auxiliary","auxiliary_check":check}
        def plan_group(g):
            return next(x for x in g["parallel_groups"] if x["id"]=="plan")
        # widen the plan group to adversarial width 4 with one auxiliary leg
        def widen(g):
            group=plan_group(g)
            group["width_by_intensity"]["adversarial"]=4
            group["legs"]=group["legs"]+[aux("simplicity")]
        r=broken(widen)
        self.assertRaisesRegex(T.TopologyError,"declared width at most 3",T.validate_registry,r)
        # a valid 2-peer + 1-auxiliary 3-way compiles. AC 5 requires the
        # ARBITER's gate to declare it, and `plan` is a pipeline-stage anchor,
        # so that is its downstream review-worker `plan-check` -- never `plan`'s
        # own gate, which is the proposition G1 disproved.
        def add_three(g):
            group=plan_group(g)
            group["width_by_intensity"]["thorough"]=3
            group["legs"]=group["legs"][:2]+[aux("simplicity")]
        r=broken(add_three)
        recipe=next(x for x in r["recipes"] if x["capability"]=="autopilot-code")
        r["completion_gate_contracts"]["code-plan-check"]["auxiliary_arbiter"]=True
        T.validate_registry(r)
        # and declaring it on the anchor's own gate does not satisfy the rule
        r=broken(add_three)
        r["completion_gate_contracts"]["code-plan"]["auxiliary_arbiter"]=True
        self.assertRaisesRegex(T.TopologyError,"must declare auxiliary_arbiter",
                               T.validate_registry,r)
        # a single-peer group violates the declared-width peer floor
        def single_peer(g):
            group=plan_group(g)
            group["legs"]=group["legs"][:1]+[aux("simplicity"),aux("edge-case")]
        r=broken(single_peer)
        self.assertRaisesRegex(T.TopologyError,"at least two peer legs",T.validate_registry,r)
    def test_ac5_auxiliary_verdict_enum_cannot_hold_a_blocking_value(self):
        # AC 5 (back half): an auxiliary leg's advisory semantics are enforced by
        # the SHAPE of its verdict enum, not by convention. Every registered
        # auxiliary-check unit may only say "findings"/"none"; nothing in its
        # vocabulary can hold a stage's gate. Contrast with the arbiter units,
        # whose enums do carry a blocking-capable value.
        import re as _re
        from pathlib import Path as _P
        units=_P(__file__).resolve().parents[1]/"roles"/"units"
        blocking={"issues","changes-required","blocked","fail","failed","error",
                  "partial","reject","rejected","memos-added"}
        registered=self.r["auxiliary_check_units"]
        self.assertEqual(sorted(registered),
            ["assumption-check","edge-case-check","failure-mode-check",
             "simplicity-check","test-gap-check"])
        for check,unit in sorted(registered.items()):
            with self.subTest(auxiliary_check=check):
                text=(units/f"{unit}.md").read_text(encoding="utf-8")
                found=_re.search(r"^  verdict:\s*\[([^\]]*)\]",text,_re.MULTILINE)
                self.assertIsNotNone(found,f"{unit} declares no verdict enum")
                values={token.strip() for token in found.group(1).split(",") if token.strip()}
                self.assertEqual(values,{"findings","none"})
                self.assertFalse(values & blocking)
        # The control group must be units that really ARE arbiters. `qa/plan-review`
        # is the `plan-check` ANCHOR, and after G1 an anchor is never the arbiter;
        # using it made the contrast say less than it looked like it said. These
        # two are the units bound to the registry's only node arbiters --
        # `research/research-survey` on `synthesis`, `research/plan-review` on
        # `review`.
        for arbiter in ("research/research-survey","research/plan-review"):
            text=(units/f"{arbiter}.md").read_text(encoding="utf-8")
            found=_re.search(r"^  verdict:\s*\[([^\]]*)\]",text,_re.MULTILINE)
            values={token.strip() for token in found.group(1).split(",") if token.strip()}
            self.assertTrue(values & blocking,f"{arbiter} carries no blocking verdict")
    def test_leg_class_stamped_on_realized_nodes(self):
        # The compiler stamps leg_class (and auxiliary_check for auxiliary legs)
        # onto realized nodes in _expand_parallel_groups.
        r=copy.deepcopy(self.r); T.validate_registry(r)
        code=next(x for x in r["recipes"] if x["capability"]=="autopilot-code")
        nodes=json.loads(json.dumps(code["standard_plus"]["nodes"]))
        from pathlib import Path as _P
        _S=importlib.util.spec_from_file_location("capability_route",_P(__file__).resolve().parents[1]/"utilities"/"capability-route.py")
        _CR=importlib.util.module_from_spec(_S); _S.loader.exec_module(_CR)
        nodes=_CR._expand_parallel_groups(nodes,code["standard_plus"]["parallel_groups"],"strong",
            code["capability"],
            auxiliary_check_units=r.get("auxiliary_check_units"))
        stamped={n["id"]:n.get("leg_class") for n in nodes if "parallel_group" in n}
        self.assertEqual(stamped["plan"],"peer")
        self.assertEqual(stamped["plan-alternative"],"peer")
        for group in code["standard_plus"]["parallel_groups"]:
            for leg in group["legs"]:
                self.assertIn(leg["leg_class"],("peer","auxiliary"))
        aux_nodes=_CR._expand_parallel_groups(
            json.loads(json.dumps(code["standard_plus"]["nodes"])),
            code["standard_plus"]["parallel_groups"], "thorough", code["capability"],
            auxiliary_check_units=r.get("auxiliary_check_units"))
        aux_nodes={n["id"]:n for n in aux_nodes if n.get("leg_class")=="auxiliary"}
        self.assertEqual(aux_nodes["plan-check-simplicity"]["auxiliary_check"],"simplicity-check")
        self.assertEqual(aux_nodes["plan-check-simplicity"]["unit"],"qa/simplicity-check")
        self.assertEqual(aux_nodes["plan-check-simplicity"]["role"],"fast reviewer")
    def test_owner_profile_policy_and_semantic_owner_census(self):
        self.assertEqual(self.r["owner_profile_by_intensity"], {
            "quick": "balanced-deep", "standard": "deep", "strong": "deep",
            "thorough": "deep", "adversarial": "deep",
        })
        expected = {
            ("autopilot-apply", ("default",)): ["handback"],
            ("autopilot-lab", ("eval",)): ["publish", "sync"],
            ("autopilot-lab", ("setup",)): ["handoff"],
            ("autopilot-refine", ("default",)): ["transaction"],
            ("autopilot-ship", ("default",)): ["release-setup", "deploy"],
            ("autopilot-ship", ("package",)): ["package"],
            ("autopilot-spec", ("api", "app", "cli", "library", "research", "update")): [
                "prd-transaction"
            ],
        }
        observed = {}
        for recipe in self.r["recipes"]:
            key = (recipe["capability"], tuple(recipe["modes"]))
            self.assertEqual(recipe["quick"]["model_profile"], "balanced-deep")
            owners = [
                node for node in recipe["standard_plus"]["nodes"]
                if node.get("kind") == "capability-owner"
                and node.get("unit") == "_kernel/owner"
            ]
            if owners:
                observed[key] = [node["id"] for node in owners]
            for node in owners:
                self.assertEqual(node["dispatch_depth"], 1)
                self.assertEqual(node["model_profile"], "deep")
                self.assertEqual(node["role"], "deep orchestrator")
        self.assertEqual(observed, expected)
    def test_owner_profile_policy_drift_fails_closed(self):
        r=copy.deepcopy(self.r); r["recipes"][0]["quick"]["model_profile"]="light"
        self.assertRaisesRegex(T.TopologyError,"must match",T.validate_registry,r)
        r=copy.deepcopy(self.r); r["owner_profile_by_intensity"]["strong"]="balanced-deep"
        self.assertRaisesRegex(T.TopologyError,"must be uniform",T.validate_registry,r)
        r=copy.deepcopy(self.r); owner=r["recipes"][0]["standard_plus"]["nodes"][2]
        owner["model_profile"]="balanced-deep"
        self.assertRaisesRegex(T.TopologyError,"semantic capability owner",T.validate_registry,r)
        r=copy.deepcopy(self.r); owner=r["recipes"][0]["standard_plus"]["nodes"][2]
        owner["dispatch_depth"]=2
        self.assertRaisesRegex(T.TopologyError,"semantic capability owner",T.validate_registry,r)
        r=copy.deepcopy(self.r); owner=r["recipes"][0]["standard_plus"]["nodes"][2]
        owner["role"]="deep maker"
        self.assertRaisesRegex(T.TopologyError,"reserved unit",T.validate_registry,r)
    def test_non_owner_nodes_and_parallel_groups_match_frozen_full_field_census(self):
        observed = {}
        for recipe in self.r["recipes"]:
            if recipe["capability"] == T.UNIT_CAPABILITY:
                continue  # added after this census was frozen; its shape check is route_unit.test.py
            key = (recipe["capability"], tuple(recipe["modes"]))
            non_owners = [
                node for node in recipe["standard_plus"]["nodes"]
                if not (
                    node.get("kind") == "capability-owner"
                    and node.get("unit") == "_kernel/owner"
                )
            ]
            groups = recipe["standard_plus"].get("parallel_groups", [])
            observed[key] = (
                full_field_digest(non_owners),
                full_field_digest(groups),
            )
        self.assertEqual(observed, PRESERVED_FULL_FIELD_DIGESTS)
    def test_gate_contract_missing_entry(self):
        r=copy.deepcopy(self.r); del r["completion_gate_contracts"]["apply-hash"]
        self.assertRaisesRegex(T.TopologyError,"completion_gate_contracts entry",T.validate_registry,r)
        r=copy.deepcopy(self.r); r["completion_gate_contracts"]["apply-verify"]["unit"]="qa/test"
        self.assertRaisesRegex(T.TopologyError,"carrying node's unit",T.validate_registry,r)
    # regression ①: every recipe's write_scope/outputs must classify into a
    # declared artifact_buckets anchor; a new top-level directory scope, a
    # recipe with no artifact_scope, and a parallel leg that escapes its
    # anchor must all fail closed.
    def test_bucket_anchor_rejects_top_level_directory_escape(self):
        r=copy.deepcopy(self.r)
        d=next(x for x in r["recipes"] if x["capability"]=="autopilot-design")
        next(n for n in d["standard_plus"]["nodes"] if n["id"]=="build")["write_scope"]=["design/**","tokens/**","components/**"]
        self.assertRaisesRegex(T.TopologyError,"matches no declared cycle_anchor",T.validate_registry,r)
        r=copy.deepcopy(self.r)
        s=next(x for x in r["recipes"] if x["capability"]=="autopilot-spec")
        next(n for n in s["standard_plus"]["nodes"] if n["id"]=="review")["write_scope"]=["reviews/spec/**"]
        self.assertRaisesRegex(T.TopologyError,"matches no declared cycle_anchor",T.validate_registry,r)
    def test_bucket_anchor_requires_artifact_scope_on_every_recipe(self):
        r=copy.deepcopy(self.r); del r["recipes"][0]["artifact_scope"]
        self.assertRaisesRegex(T.TopologyError,"artifact_scope required",T.validate_registry,r)
    def test_bucket_anchor_rejects_missing_artifact_buckets_table(self):
        r=copy.deepcopy(self.r); del r["artifact_buckets"]
        self.assertRaisesRegex(T.TopologyError,"artifact_buckets",T.validate_registry,r)
    def test_bucket_anchor_rejects_parallel_leg_escaping_a_root_anchor(self):
        # `_parallel_path` expansion is exercised directly against
        # `_validate_bucket_anchor` (rather than through the full registry,
        # whose other nodes would need matching artifact_scope changes too):
        # a root_anchor is a fixed, wildcard-free literal, so a leg suffix
        # that pushes it outside that literal prefix is a real, detectable
        # escape -- the concrete shape D-6 regression ① guards after
        # `_parallel_path` expansion.
        recipe = {"capability": "fixture-cap", "artifact_scope": {
            "root_anchors": ["analysis_project/code"],
        }}
        registry = {"artifact_buckets": {"analysis": "analysis_project"}}
        base_scope = "analysis_project/code/**"
        expanded = [T._parallel_path(base_scope, "alternative")]
        self.assertEqual(expanded, ["analysis_project/code-alternative/**"])
        T._validate_bucket_anchor(recipe, registry, [base_scope], None, "node")  # base scope is fine
        self.assertRaisesRegex(
            T.TopologyError, "does not classify",
            T._validate_bucket_anchor, recipe, registry, expanded, None, "node-alternative",
        )
    def test_bucket_anchor_target_relative_recipes_pass_with_bare_scopes(self):
        # advisory-3: a positive fixture for the `target_relative` domain (ship,
        # apply, refine) so the classifier's fallback path is exercised, not
        # just the failure paths above.
        for capability in ("autopilot-apply", "autopilot-refine", "autopilot-ship"):
            with self.subTest(capability=capability):
                recipe = next(x for x in self.r["recipes"] if x["capability"] == capability)
                self.assertTrue(recipe["artifact_scope"].get("target_relative"))
                T.validate_registry(copy.deepcopy(self.r))
    def test_bucket_anchor_implicit_mode_rejects_reserved_top_segments(self):
        # F2: `anchor_mode: implicit` recipes had no negative check at all --
        # any bare scope that spelled a top-level pollution name used by a
        # different track's literal anchor (`reviews/`, `handoff/`, ...) was
        # accepted unexamined. These are the exact injections the review
        # measured as [ACCEPTED] before this fix.
        r=copy.deepcopy(self.r)
        code=next(x for x in r["recipes"] if x["capability"]=="autopilot-code")
        execute=next(n for n in code["standard_plus"]["nodes"] if n["id"]=="execute")
        execute["write_scope"]=["reviews/visual/**","dev_logs/**"]
        self.assertRaisesRegex(T.TopologyError,"reserved top-level segment",T.validate_registry,r)
        r=copy.deepcopy(self.r)
        draft=next(x for x in r["recipes"] if x["capability"]=="autopilot-draft")
        draft["quick"]["write_scope"]=["handoff/**"]
        self.assertRaisesRegex(T.TopologyError,"reserved top-level segment",T.validate_registry,r)
        # a recipe's own map_anchor/review_anchor top segment stays legal (draft
        # legitimately owns a top-level `reviews/` segment).
        r=copy.deepcopy(self.r)
        draft=next(x for x in r["recipes"] if x["capability"]=="autopilot-draft")
        self.assertEqual(draft["artifact_scope"]["review_anchor"],"reviews")
        T.validate_registry(r)
    def test_bucket_anchor_checks_path_shaped_outputs(self):
        # F3: `outputs` carried no anchor check at all -- write_scope and
        # outputs could silently diverge, and outputs feeds compiled `inputs`
        # for downstream nodes (F9), so a top-level escape there is just as
        # real as one in write_scope.
        r=copy.deepcopy(self.r)
        d=next(x for x in r["recipes"] if x["capability"]=="autopilot-design")
        refs=next(n for n in d["standard_plus"]["nodes"] if n["id"]=="refs")
        refs["outputs"]=["reviews/visual/x.json"]
        self.assertRaisesRegex(T.TopologyError,"matches no declared cycle_anchor",T.validate_registry,r)
        # bare symbol tokens (no "/") are compiler-substituted elsewhere and
        # must not be routed through the path-anchor check.
        r=copy.deepcopy(self.r)
        d=next(x for x in r["recipes"] if x["capability"]=="autopilot-design")
        build=next(n for n in d["standard_plus"]["nodes"] if n["id"]=="build")
        self.assertIn("tokens",build["outputs"])
        T.validate_registry(r)
    def test_bucket_anchor_rejects_parallel_leg_exhausting_the_cycle_wildcard(self):
        # F4: `_parallel_path` suffixing a scope that is exactly `<cycle>/**`
        # (no subdirectory) appends the leg suffix directly onto the cycle
        # placeholder (`designs/<cycle>-alternative/**`), which resolves to a
        # sibling *cycle*, not a sibling subdirectory inside the owning cycle.
        # This must be rejected even though the un-expanded base scope
        # (`designs/<cycle>/**`, tail == "") is a legitimate write to the
        # cycle root itself.
        recipe = {"capability": "fixture-cap", "artifact_scope": {
            "cycle_anchors": ["designs/<cycle>"], "anchor_mode": "literal",
        }}
        registry = {"artifact_buckets": {"designs": "designs/<cycle>"}}
        base_scope = "designs/<cycle>/**"
        expanded = [T._parallel_path(base_scope, "alternative")]
        self.assertEqual(expanded, ["designs/<cycle>-alternative/**"])
        T._validate_bucket_anchor(recipe, registry, [base_scope], None, "node")  # base tail=="" is fine
        self.assertRaisesRegex(
            T.TopologyError, "exhausts its anchor",
            T._validate_bucket_anchor, recipe, registry, expanded, None, "node-alternative",
            require_anchor_tail=True,
        )
    def test_bucket_anchor_real_design_leg_expansion_still_validates(self):
        # Positive companion to the fixture above: the actual registry's
        # design parallel legs (suffixing a leaf directory, not the cycle
        # placeholder) must keep validating after the F4 fix.
        T.validate_registry(copy.deepcopy(self.r))
    def test_bucket_anchor_parallel_leg_recheck_call_site_requires_anchor_tail(self):
        # No live registry recipe can reach `tail == ""` through the real
        # call site (every map/review-worker parallel target already forces a
        # non-empty tail via its own map_anchor/review_anchor containment
        # check, before the leg re-check ever runs) -- so the only way to
        # prove `_validate_recipe`'s actual parallel-leg call site (not just
        # the fixture above) is wired with `require_anchor_tail=True` is to
        # observe the live call, not construct a registry that trips it.
        calls = []
        original = T._validate_bucket_anchor
        def spy(*args, **kwargs):
            calls.append(kwargs.get("require_anchor_tail", False))
            return original(*args, **kwargs)
        T._validate_bucket_anchor = spy
        try:
            T.validate_registry(copy.deepcopy(self.r))
        finally:
            T._validate_bucket_anchor = original
        self.assertIn(True, calls)
    def test_bucket_anchor_rejects_undeclared_cycle_anchor(self):
        # F10: a cycle_anchor must itself be a declared artifact_buckets value,
        # exactly like root_anchors already required -- otherwise a recipe can
        # declare an anchor for a bucket nobody registered.
        r=copy.deepcopy(self.r)
        spec=next(x for x in r["recipes"] if x["capability"]=="autopilot-spec")
        spec["artifact_scope"]["cycle_anchors"]=["rogue/<cycle>"]
        self.assertRaisesRegex(T.TopologyError,"not a declared artifact bucket",T.validate_registry,r)
    def test_bucket_anchor_component_spec_resolves_without_swallowing_internal(self):
        # F10: restoring `spec/<component>` must not let the `<component>`
        # wildcard absorb the reserved `_internal` segment (which would make
        # the flat `spec/_internal/**` form indistinguishable from a component
        # path and break map/review containment for the common flat case).
        spec=next(x for x in self.r["recipes"] if x["capability"]=="autopilot-spec")
        self.assertEqual(spec["artifact_scope"]["cycle_anchors"], ["spec", "spec/<component>"])
        self.assertIn("spec/<component>/prd.md", spec["quick"]["write_scope"])
        transaction=next(n for n in spec["standard_plus"]["nodes"] if n["id"]=="prd-transaction")
        self.assertIn("spec/<component>/prd.md", transaction["outputs"])
        self.assertIn("spec/<component>/_internal/versions/**", transaction["write_scope"])
        T._validate_bucket_anchor(
            spec, self.r, ["spec/mycomp/_internal/research/**"], "map-worker", "research"
        )
        T._validate_bucket_anchor(
            spec, self.r, ["spec/_internal/research/**"], "map-worker", "research"
        )
    def test_unit_choices_membership(self):
        r=copy.deepcopy(self.r); code=next(x for x in r["recipes"] if x["capability"]=="autopilot-code")
        execute=next(n for n in code["standard_plus"]["nodes"] if n["id"]=="execute")
        execute["unit_choices"]=[c for c in execute["unit_choices"] if c!=execute["unit"]]
        self.assertRaisesRegex(T.TopologyError,"unit_choices",T.validate_registry,r)


_WB_PATH = Path(__file__).resolve().parents[1] / "utilities" / "worker_bootstrap.py"
_WB_SPEC = importlib.util.spec_from_file_location("worker_bootstrap_for_topology_test", _WB_PATH)
WB = importlib.util.module_from_spec(_WB_SPEC)
_WB_SPEC.loader.exec_module(WB)


class DepthOneFrameNeverReachesWorkerTypeForKindTest(unittest.TestCase):
    """frame-universal (2026-09-10): a depth-1 frame node is launched only
    through utilities/dispatch-owner.py, a code path that never imports
    worker_type_for_kind. That function's only callers --
    utilities/dispatch-node.py:530 and
    utilities/stage-dispatch-fallback.py:1064,:1512 -- are depth-2
    stage-dispatch paths a depth-1 node structurally cannot reach. If a
    depth-1 frame node ever did reach it, WORKER_KIND_TYPES (deliberately
    unchanged here: "map-worker" -> "support") would silently overwrite the
    launch tuple's own worker_type=frame. This pins the two structural facts
    the decoupling relies on, rather than leaving them an assumption:
    (1) worker_type_for_kind can never itself resolve to "frame", and
    (2) no registry node of a kind that function knows how to resolve is ever
    declared at dispatch_depth 1.
    """

    def test_worker_type_for_kind_never_yields_frame(self):
        for kind in WB.WORKER_KIND_TYPES:
            with self.subTest(kind=kind):
                self.assertNotEqual(WB.worker_type_for_kind(kind), "frame")

    def test_no_kind_worker_type_for_kind_resolves_is_ever_depth_one(self):
        # "capability-owner" legitimately IS depth 1, but an owner is launched
        # through a wholly different path (dispatch-owner.py / capability-route.py),
        # never through worker_type_for_kind in the depth-2 stage-dispatch flow
        # this pins; only the three kinds that resolve to a NON-owner bootstrap
        # type are the ones a depth-1 frame node must never be confused with.
        registry = T.load_registry()
        non_owner_kinds = {
            kind for kind, worker_type in WB.WORKER_KIND_TYPES.items()
            if worker_type != "owner"
        }
        for recipe in registry["recipes"]:
            nodes = recipe.get("standard_plus", {}).get("nodes", [])
            for node in nodes:
                if T.is_unit_template_node(recipe, node):
                    continue  # its worker type is the unit head's, declared on the realized node (route_unit.test.py)
                if node.get("kind") in non_owner_kinds:
                    with self.subTest(
                        capability=recipe.get("capability"), node=node.get("id")
                    ):
                        if node.get("worker_type") == "frame":
                            # The frame bootstrap legs are depth-1 non-owner
                            # nodes on purpose -- that is the whole point of
                            # the layer. They do NOT weaken the invariant this
                            # test exists for, which is that a depth-1 node's
                            # worker type is never resolved through kind-based
                            # fallback: they declare `worker_type` themselves,
                            # so `worker_type_for_kind` is never consulted for
                            # them. Assert exactly that instead of the
                            # accidental side-effect ("therefore no depth-1
                            # non-owner node exists at all") the original
                            # blanket assertion also happened to pin.
                            self.assertEqual(node.get("unit"), "plan/frame")
                            continue
                        self.assertNotEqual(node.get("dispatch_depth"), 1)

    def test_every_depth_one_non_owner_node_declares_its_own_worker_type(self):
        # The invariant behind the exemption above, stated positively and
        # checked for every recipe: a depth-1 node may not fall through to
        # `worker_type_for_kind`, so it must carry an explicit `worker_type`.
        registry = T.load_registry()
        non_owner_kinds = {
            kind for kind, worker_type in WB.WORKER_KIND_TYPES.items()
            if worker_type != "owner"
        }
        seen = 0
        for recipe in registry["recipes"]:
            for node in recipe.get("standard_plus", {}).get("nodes", []):
                if T.is_unit_template_node(recipe, node):
                    continue  # its worker type is the unit head's, declared on the realized node (route_unit.test.py)
                if (node.get("kind") in non_owner_kinds
                        and node.get("dispatch_depth") == 1):
                    with self.subTest(
                        capability=recipe.get("capability"), node=node.get("id")
                    ):
                        self.assertIn("worker_type", node)
                        self.assertNotEqual(
                            node["worker_type"],
                            WB.worker_type_for_kind(node["kind"]),
                            "a depth-1 node whose declared worker_type equals the "
                            "kind fallback cannot prove the fallback was not used",
                        )
                    seen += 1
        self.assertEqual(seen, 12)  # five standard+ recipes x two frame legs, plus route-frame's two


class PartCatalogTest(unittest.TestCase):
    """SD-165: the catalog describes, widens and adds; it never redefines a recipe."""
    def setUp(self):
        self.r = T.load_registry()
        self.parts = self.r["part_catalog"]["parts"]
    def invalid(self, mutate, message):
        r = copy.deepcopy(self.r); mutate(r["part_catalog"], r)
        self.assertRaisesRegex(T.TopologyError, message, T.validate_registry, r)
    def test_every_recipe_stage_has_one_row_and_a_summary(self):
        T.validate_registry(self.r)
        stages = {f"{r['capability']}:{n['id']}" for r in self.r["recipes"] for n in r["standard_plus"]["nodes"]
                  if r["capability"] not in T.COMPILER_INTERNAL_CAPABILITIES}  # never composable, no catalog parts
        optional = {part for part, row in self.parts.items() if "optional" in row}
        self.assertEqual(set(self.parts), stages | optional)
        self.assertEqual(optional, {"autopilot-design:render", "autopilot-lab:diagnose", "autopilot-lab:eval-spec", "autopilot-lab:eval-smoke",
                                    "autopilot-lab:resume-run", "autopilot-lab:host-run",
                                    "analyze-project:analysis"})
        self.invalid(lambda c, r: c["parts"].pop("audit:inspect"), "lacks a row for recipe stages")
        self.invalid(lambda c, r: c["parts"]["audit:inspect"].update(summary=""), "one-line summary")
        self.invalid(lambda c, r: c["parts"]["audit:inspect"].update(gate="x"), "unknown catalog fields")
        self.invalid(lambda c, r: c["parts"].update({"audit:nope": {"summary": "x"}}), "not a recipe stage")
        self.invalid(lambda c, r: c.update(extra=1), "exactly schema_version, frame, hosts, parts")
    def test_a_registry_without_the_catalog_is_still_valid(self):
        r = copy.deepcopy(self.r); del r["part_catalog"]
        for gate in ("lab-diagnose", "lab-eval-spec"): del r["completion_gate_contracts"][gate]
        T.validate_registry(r)
        self.assertEqual(T.part_row(r, "audit:report"), {})
        self.assertEqual(T.borrowable_parts(r, r["recipes"][0]), [])
    def test_source_writing_and_owner_parts_cannot_be_declared_shareable(self):
        self.invalid(lambda c, r: c["parts"]["autopilot-code:execute"].update(shareable=True),
                     "write outside the cycle cannot be shared")
        self.invalid(lambda c, r: c["parts"]["autopilot-lab:publish"].update(shareable=True), "cannot be shared")
        self.invalid(lambda c, r: c["parts"]["autopilot-design:build"].update(shareable=True),
                     "only an implicit-anchor recipe")
        self.invalid(lambda c, r: c["parts"]["audit:report"].update(hosts=["audit"]), "hosts is only valid")
        self.invalid(lambda c, r: c["parts"]["autopilot-lab:smoke"].update(hosts=["nope"]), "known capabilities")
    def test_widened_choices_and_name_mapping_are_checked(self):
        self.invalid(lambda c, r: c["parts"]["autopilot-code:execute"].update(unit_choices=["dev/backend"]),
                     "cannot redefine the node's own")
        self.invalid(lambda c, r: c["parts"]["autopilot-lab:metrics"].update(unit_choices=["qa/ml-debug"]),
                     "not in unit_choices")
        self.invalid(lambda c, r: c["parts"]["autopilot-lab:eval-run"].update(input_names={"nope": "eval-spec.md"}),
                     "input_names must map")
        self.invalid(lambda c, r: c["parts"]["autopilot-lab:eval-run"].update(input_names={"eval-spec": "nope.md"}),
                     "input_names must map")
    def test_optional_part_is_validated_as_a_node_of_its_recipe(self):
        def wrong_gate(c, r): c["parts"]["autopilot-lab:diagnose"]["optional"]["node"]["completion_gate"] = "lab-metrics"
        self.invalid(wrong_gate, "carrying node's unit")
        def escape(c, r): c["parts"]["autopilot-lab:diagnose"]["optional"]["node"]["write_scope"] = ["metrics.jsonl"]
        self.invalid(escape, "reviewer may write isolated verdicts only|outputs outside write_scope")
        def order(c, r): c["parts"]["autopilot-lab:diagnose"]["optional"]["after"] = ["scaffold"]
        self.invalid(order, "must name stages of its recipe")
        def renamed(c, r): c["parts"]["autopilot-lab:diagnose"]["optional"]["node"]["id"] = "other"
        self.invalid(renamed, "node id must equal the stage id")
        self.assertEqual([stage for stage, _row in T.recipe_optional_parts(
            self.r, T.resolve_recipe(self.r, "autopilot-lab", "eval"))],
            ["diagnose", "eval-spec", "eval-smoke", "host-run"])
        self.assertEqual([stage for stage, _row in T.recipe_optional_parts(
            self.r, T.resolve_recipe(self.r, "autopilot-lab", "setup"))], ["resume-run", "host-run"])
        def unsafe_resource(c, r):
            c["parts"]["autopilot-lab:resume-run"]["optional"]["node"]["continuation"] = {"kind": "inline-next"}
        self.invalid(unsafe_resource, "optional part must be")
        def undetached_resource(c, r):
            c["parts"]["autopilot-lab:host-run"]["optional"]["node"]["resource_transport"] = "inline"
        self.invalid(undetached_resource, "optional part must be")
        def unsupervised_host(c, r):
            c["parts"]["autopilot-lab:host-run"]["optional"]["node"]["continuation"] = {"kind": "inline-next"}
        self.invalid(unsupervised_host, "optional part must be")
        def unknown_need(c, r):
            c["parts"]["autopilot-lab:host-run"]["execution_needs"] = ["host-process", "root"]
        self.invalid(unknown_need, "invalid execution_needs")
    def test_supervised_resource_parts_declare_their_own_policy_and_needs(self):
        resume = self.parts["autopilot-lab:resume-run"]
        self.assertEqual(resume["optional"]["node"]["resource_policy"], "verified-resume")
        self.assertEqual(resume["execution_needs"], ["compute-hosts"])
        host = self.parts["autopilot-lab:host-run"]
        node = host["optional"]["node"]
        self.assertEqual(host["execution_needs"], ["host-process"])
        self.assertEqual((node["kind"], node["resource_transport"], node["continuation"]),
                         ("resource-runner", "detached-process", {"kind": "supervised"}))
        self.assertNotIn("resource_policy", node)
        self.assertNotIn("start_approval", host)
        self.assertEqual(host["hosts"], ["autopilot-code", "autopilot-lab"])
        # The probe follows the recipe's own check: a terminal-only resource stays invalid.
        for mode in ("setup", "eval"):
            recipe = T.resolve_recipe(self.r, "autopilot-lab", mode)
            self.assertIn("host-run", [stage for stage, _row in T.recipe_optional_parts(self.r, recipe)])
    def test_unit_io_gate_accepts_a_declared_choice_only(self):
        r = copy.deepcopy(self.r)
        lab = T.resolve_recipe(r, "autopilot-lab", "setup")
        node = next(n for n in lab["standard_plus"]["nodes"] if n["id"] == "scaffold")
        node.update(unit="dev/backend", role=T._unit_frontmatter("dev/backend")["role"])
        T._validate_gate_contracts(lab, r)  # dev/new-lib (the gate's unit) is a declared choice
        node["unit_choices"] = ["dev/backend"]
        self.assertRaisesRegex(T.TopologyError, "carrying node's unit", T._validate_gate_contracts, lab, r)
    def test_relocation_lands_in_every_host_scope_class(self):
        synthesis = lambda host, mode: T.resolve_shared_part(
            self.r, T.resolve_recipe(self.r, host, mode), "autopilot-research:synthesis")
        move = lambda part, kind, path: T.relocate_part_path(part["scope"], kind, part["capability"], part["stage"], path)
        self.assertEqual(move(synthesis("autopilot-code", "dev"), "pipeline-stage", "cards/**"),
                         ["parts/autopilot-research/synthesis/cards/**"])
        self.assertEqual(move(synthesis("audit", "default"), "pipeline-stage", "cards/**"),
                         ["parts/autopilot-research/synthesis/cards/**"])
        self.assertEqual(move(synthesis("autopilot-design", "default"), "pipeline-stage", "cards/**"), [
            "designs/parts/autopilot-research/synthesis/cards/**",
            "spec/design/parts/autopilot-research/synthesis/cards/**"])
        audit = T.resolve_recipe(self.r, "audit", "default")
        retrieval = T.resolve_shared_part(self.r, audit, "autopilot-research:retrieval")
        self.assertEqual(retrieval["merged_anchor"], "map_anchor")
        self.assertNotIn("map_anchor", audit["artifact_scope"])  # the recipe itself is untouched
        moved = move(retrieval, "map-worker", "shards/retrieval/**")
        self.assertEqual(moved, ["shards/parts/autopilot-research/retrieval/shards/retrieval/**"])
        for suffix in ("alternative", "assumption"):  # a realized leg stays inside the part directory
            leg = T._parallel_path(moved[0], suffix)
            self.assertTrue(leg.startswith("shards/parts/autopilot-research/retrieval/"), leg)
            T._validate_bucket_anchor(dict(audit, artifact_scope=retrieval["scope"]), self.r, [leg], None,
                                      "leg", require_anchor_tail=True)
        smoke = T.resolve_shared_part(self.r, T.resolve_recipe(self.r, "autopilot-code", "dev"), "autopilot-lab:smoke")
        attestation = move(smoke, "review-worker", "reviews/smoke-attestation.json")[0]
        self.assertEqual(attestation, "_internal/parts/autopilot-lab/smoke/reviews/smoke-attestation.json")
        self.assertTrue(T._parallel_path(attestation, "alternative").startswith("_internal/parts/autopilot-lab/smoke/"))
    def test_what_cannot_be_borrowed_resolves_to_none(self):
        audit = T.resolve_recipe(self.r, "audit", "default")
        research = T.resolve_recipe(self.r, "autopilot-research", "academic")
        apply = T.resolve_recipe(self.r, "autopilot-apply", "default")
        for host, part in ((audit, "autopilot-code:execute"), (audit, "autopilot-lab:nope"),
                           (audit, "autopilot-research:report"), (audit, "autopilot-lab:full-run"),
                           (research, "autopilot-research:retrieval"), (apply, "autopilot-research:retrieval")):
            self.assertIsNone(T.resolve_shared_part(self.r, host, part), part)
        self.assertEqual(T.borrowable_parts(self.r, audit), [
            "autopilot-draft:quality-review", "autopilot-draft:fact-verify", "autopilot-research:retrieval",
            "autopilot-research:synthesis", "autopilot-lab:diagnose", "analyze-project:analysis"])
        self.invalid(lambda c, r: c["hosts"].update({"autopilot-code": {"map_anchor": "shards"}}),
                     "redeclares an anchor its recipe already has")
    def test_only_read_workers_travel_and_resources_keep_their_hosts(self):
        # Routing fragment 10: the parts another kind may borrow are read-only workers; the parts
        # that hold a resource stay limited to their hosts; writers and owners stay home.
        shared = sorted(part for part, row in self.parts.items() if row.get("shareable"))
        self.assertEqual(shared, [
            "analyze-project:analysis", "audit:inspect", "autopilot-draft:fact-verify",
            "autopilot-draft:quality-review", "autopilot-lab:diagnose", "autopilot-lab:full-run",
            "autopilot-lab:host-run", "autopilot-lab:smoke", "autopilot-research:retrieval",
            "autopilot-research:synthesis"])
        writers = []
        for part in shared:
            node = T.part_recipe(self.r, part)[1]
            row = self.parts[part]
            if node["kind"] == "resource-runner" or row.get("execution_needs"):
                self.assertEqual(row.get("hosts"), ["autopilot-code", "autopilot-lab"], part)
                continue
            if T._unit_frontmatter(node["unit"])["read_only"] != "true":
                writers.append(part)
            self.assertIsNone(row.get("start_approval"), part)
            self.assertNotEqual((node.get("continuation") or {}).get("kind"), "human-gate", part)
        # The two research parts predate this rule; their unit writes shards and summaries only.
        self.assertEqual(writers, ["autopilot-research:retrieval", "autopilot-research:synthesis"])
        for part in ("autopilot-draft:draft-production", "autopilot-draft:finalize", "autopilot-research:report",
                     "autopilot-refine:review", "autopilot-code:execute", "autopilot-code:report"):
            self.assertNotIn(part, shared, part)
        # The analysis part lands in every composable kind but its own.
        hosts = [r for r in self.r["recipes"] if r["capability"] not in T.COMPILER_INTERNAL_CAPABILITIES]
        for host in hosts:
            found = T.resolve_shared_part(self.r, host, "analyze-project:analysis")
            self.assertEqual(found is None, host["capability"] == "analyze-project", host["capability"])
        analysis = T.part_recipe(self.r, "analyze-project:analysis")[1]
        self.assertEqual((analysis["kind"], analysis["unit"], analysis["completion_gate"]),
                         ("pipeline-stage", "analysis/analyze", "analysis-answer"))
        self.assertEqual(self.r["completion_gate_contracts"]["analysis-answer"],
                         {"kind": "unit-io", "unit": "analysis/analyze"})
        self.assertIn("analysis", self.r["unit_families"])
    def test_the_write_unit_takes_the_draft_and_apply_nodes_only(self):
        # Routing fragment 11 (writing half): editorial/write drafts the document and applies an
        # approved revision. Every other node of the two units it replaced keeps its unit.
        def users(unit):
            found = set()
            for r in self.r["recipes"]:
                for n in r["standard_plus"]["nodes"]:
                    if n.get("unit") == unit:
                        found.add(f"{r['capability']}:{n['id']}")
                    elif unit in (n.get("unit_choices") or []):
                        found.add(f"{r['capability']}:{n['id']}:choice")
            for part, row in self.parts.items():
                if unit in (row.get("unit_choices") or []):
                    found.add(f"{part}:choice")
                if ((row.get("optional") or {}).get("node") or {}).get("unit") == unit:
                    found.add(part)
            return found
        self.assertEqual(users("editorial/write"), {"autopilot-draft:draft-production", "autopilot-apply:apply"})
        self.assertEqual(users("research/research-survey"), {
            "autopilot-draft:material-strategy", "autopilot-research:retrieval", "autopilot-research:synthesis",
            "autopilot-research:report", "autopilot-spec:research", "analyze-project:analyze",
            "analyze-user:profile", "audit:report:choice"})
        self.assertEqual(users("dev/refactor"), {"autopilot-code:execute:choice", "autopilot-lab:scaffold:choice"})
        # Same model grade, write scope and gate as before; only the unit and the role it names moved.
        draft = next(n for n in T.resolve_recipe(self.r, "autopilot-draft", "doc")["standard_plus"]["nodes"]
                     if n["id"] == "draft-production")
        apply = next(n for n in T.resolve_recipe(self.r, "autopilot-apply", "default")["standard_plus"]["nodes"]
                     if n["id"] == "apply")
        self.assertEqual((draft["role"], draft["model_profile"], draft["write_scope"], draft["completion_gate"]),
                         ("deep editor", "balanced-deep", ["target-artifact", "draft/**"], "draft-production"))
        self.assertEqual((apply["role"], apply["model_profile"], apply["write_scope"], apply["completion_gate"]),
                         ("deep editor", "light", ["target-artifact", "apply-log/**"], "apply-hash"))
        self.assertEqual(self.r["completion_gate_contracts"]["draft-production"],
                         {"kind": "unit-io", "unit": "editorial/write"})
        # A writing worker is not lent to another kind (user decision, 11-26).
        for part in ("autopilot-draft:draft-production", "autopilot-apply:apply"):
            self.assertNotIn("shareable", self.parts[part], part)
            self.assertIsNone(T.resolve_shared_part(self.r, T.resolve_recipe(self.r, "autopilot-code", "dev"), part))
        head = T._unit_frontmatter("editorial/write")
        self.assertEqual((head["worker_type"], head["read_only"], head["field"]), ("stage", "false", None))
    def test_digest_ignores_the_catalog_until_a_recipe_uses_it(self):
        before = {c: T.capability_registry_digest(self.r, c) for c in ("audit", "autopilot-lab", "autopilot-code")}
        r = copy.deepcopy(self.r)
        r["part_catalog"]["parts"]["audit:report"]["summary"] = "changed"
        r["part_catalog"]["parts"]["autopilot-research:retrieval"]["shareable"] = False
        r["part_catalog"]["hosts"]["audit"]["map_anchor"] = "elsewhere"
        self.assertEqual({c: T.capability_registry_digest(r, c) for c in before}, before)
        self.assertNotEqual(T.registry_digest(r), T.registry_digest(self.r))
        composed = {"capability": "audit", "compose": {
            "base_capability": "audit", "parts": ["autopilot-research:retrieval"]}}
        using = T.capability_registry_digest(self.r, "audit", [composed])
        self.assertNotEqual(using, T.capability_registry_digest(r, "audit", [composed]))
        plain = {"capability": "audit", "compose": {"base_capability": "audit"}}
        self.assertEqual(T.capability_registry_digest(self.r, "audit", [plain]),
                         T.capability_registry_digest(r, "audit", [plain]))
        origin = copy.deepcopy(self.r)  # the borrowed part's origin recipe is part of what the route derives from
        T.resolve_recipe(origin, "autopilot-research", "academic")["standard_plus"]["nodes"][0]["role"] = "changed"
        self.assertNotEqual(using, T.capability_registry_digest(origin, "audit", [composed]))
        self.assertEqual(T.capability_registry_digest(self.r, "audit", [plain]),
                         T.capability_registry_digest(origin, "audit", [plain]))
    def test_frame_is_one_part_and_recipe_frames_are_its_aliases(self):
        frame = self.r["part_catalog"]["frame"]
        self.assertEqual(set(frame["briefs"]), {
            "autopilot-code", "autopilot-design", "autopilot-draft", "autopilot-refine", "autopilot-spec"})
        self.assertEqual(T.frame_brief_inputs(self.r, "autopilot-code"), frame["brief_outputs"])
        self.assertEqual(T.frame_brief_inputs(self.r, "autopilot-spec"), [
            "spec/_internal/research/frame/direction-brief.md",
            "spec/_internal/research/frame-alternative/direction-brief.md"])
        self.assertEqual(T.frame_brief_inputs(self.r, "audit"), [])
        self.invalid(lambda c, r: c["frame"]["template"].update(unit="plan/plan-author"),
                     "frame alias differs from the catalog template")
        self.invalid(lambda c, r: c["frame"]["briefs"]["autopilot-code"].update(consumer="execute"),
                     "frame brief mapping does not match")
        self.invalid(lambda c, r: c["frame"]["briefs"].pop("autopilot-spec"), "cover exactly the recipes")


if __name__ == "__main__": unittest.main()
