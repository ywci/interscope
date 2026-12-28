# tests/sat_gate/test_houdini_assembler.py

from isir.verification.sat_gate.hint_pool import HintPool
from isir.verification.sat_gate.lemma_hint import LemmaHint, HintProvenance
from isir.verification.sat_gate.houdini_assembler import (
    snapshot_from_pool, HoudiniCandidateSnapshot,
)


def _hint(i, cube=None):
    return LemmaHint(
        hint_id=f"h{i}",
        source_obligation_id="o1",
        source_cti_cube=frozenset(),
        generalized_cube=frozenset(cube or {("x", 1)}),
        candidate_predicate=f"(lt (read x) {i})",
        provenance=HintProvenance.CTI_PROBE_UNSAT,
    )


def test_snapshot_only_offered_or_accepted_and_is_frozen():
    pool = HintPool(ttl_steps=100)
    for i in (1, 2, 3):
        pool.offer(_hint(i), 0)
    pool.accept("h2")
    pool.reject("h3")
    snap = snapshot_from_pool(pool, max_candidates=10, epoch=7)
    assert [c.hint_id for c in snap.candidates] == ["h1", "h2"]
    assert snap.epoch == 7 and snap.pool_size == 2 and snap.truncated is False
    # the snapshot is a frozen tuple: later pool mutations don't change it
    pool.offer(_hint(4), 0)
    assert [c.hint_id for c in snap.candidates] == ["h1", "h2"]
    assert pool.state_of("h1") == "offered"  # snapshot did not mutate lifecycle
    assert snap.candidates[0].provenance == "CTI_probe_UNSAT"
    assert snap.candidates[0].generalized_cube == (("x", 1),)
    assert snap.candidates[0].source_obligation_id == "o1"


def test_snapshot_is_bounded_and_deterministic():
    pool = HintPool(ttl_steps=100)
    for i in (3, 1, 2):
        pool.offer(_hint(i), 0)
    s1 = snapshot_from_pool(pool, max_candidates=2, epoch=1)
    s2 = snapshot_from_pool(pool, max_candidates=2, epoch=1)
    assert [c.hint_id for c in s1.candidates] == ["h1", "h2"]
    assert s1.truncated is True and s1.pool_size == 3
    assert s1.to_dict() == s2.to_dict()
    assert isinstance(s1, HoudiniCandidateSnapshot)


def _tiny_design():
    widths = {"x": 4}
    transitions = {"x": "(add (read x) 1)"}
    init = {"x": 0}
    return widths, transitions, init


def test_houdini_removes_initiation_failure():
    from isir.verification.sat_gate.houdini_assembler import run_houdini
    w, t, i = _tiny_design()
    r = run_houdini(["(eq (read x) 1)"], t, w, i)
    assert r.surviving == []
    assert r.removed[0].reason == "initiation"
    assert r.inductive is False


def test_houdini_removes_consecution_failure():
    from isir.verification.sat_gate.houdini_assembler import run_houdini
    w, t, i = _tiny_design()
    r = run_houdini(["(lt (read x) 8)"], t, w, i)
    assert r.surviving == []
    assert r.removed[0].reason == "consecution"


def test_houdini_fixpoint_survivor_is_inductive():
    from isir.verification.sat_gate.houdini_assembler import run_houdini
    w, t, i = _tiny_design()
    r = run_houdini(["(le (read x) 15)"], t, w, i)
    assert r.surviving == ["(le (read x) 15)"]
    assert r.inductive is True and r.exhausted is False
    assert r.survivors_conjunction() == "(le (read x) 15)"


def test_houdini_removes_a_refuted_group_in_one_round():
    from isir.verification.sat_gate.houdini_assembler import run_houdini
    w, t, i = _tiny_design()
    r = run_houdini(["(eq (read x) 1)", "(eq (read x) 2)"], t, w, i)
    assert r.surviving == []
    assert {x.candidate for x in r.removed} == {"(eq (read x) 1)", "(eq (read x) 2)"}
    assert all(x.round == 1 for x in r.removed)
    assert all(x.reason == "initiation" for x in r.removed)


def test_houdini_solver_budget_marks_exhausted():
    from isir.verification.sat_gate.houdini_assembler import run_houdini
    w, t, i = _tiny_design()
    r = run_houdini(["(le (read x) 15)"], t, w, i, solver_budget=1)
    assert r.exhausted is True and r.inductive is False


def test_target_entailment_screen():
    from isir.verification.sat_gate.houdini_assembler import entails
    w = {"x": 4}
    assert entails("(le (read x) 7)", "(le (read x) 8)", w) is True
    assert entails(["(le (read x) 7)", "(le (read x) 6)"], "(le (read x) 8)", w) is True
    assert entails("(le (read x) 7)", "(eq (read x) 1)", w) is False
    assert entails(None, "(le (read x) 8)", w) is False


def test_positive_example_sanity_screen():
    from isir.verification.sat_gate.houdini_assembler import sanity_screen
    w = {"x": 4}
    assert sanity_screen("(le (read x) 8)", [{"x": 0}, {"x": 8}], w) == "PASS"
    assert sanity_screen("(le (read x) 8)", [{"x": 0}, {"x": 10}], w) == "FAIL"
    assert sanity_screen("(le (read x) 8)", [], w) == "SKIPPED"


def test_houdini_core_path_uses_assumptions_and_model_group():
    from isir.verification.sat_gate.houdini_assembler import run_houdini
    w, t, i = _tiny_design()
    r = run_houdini(["(le (read x) 15)"], t, w, i, use_cores=True)
    assert r.surviving == ["(le (read x) 15)"] and r.inductive is True
    r = run_houdini(["(lt (read x) 8)"], t, w, i, use_cores=True)
    assert r.surviving == []
    assert r.removed[0].reason == "consecution"


def test_negative_example_pruning_removes_falsified_candidates():
    from isir.verification.sat_gate.houdini_assembler import (
        prune_by_negative_examples, run_houdini,
    )
    w, t, i = _tiny_design()
    kept, removed = prune_by_negative_examples(
        ["(le (read x) 8)", "(le (read x) 15)"], [{"x": 10}], w)
    assert kept == ["(le (read x) 15)"] and removed == ["(le (read x) 8)"]
    r = run_houdini(["(le (read x) 8)", "(le (read x) 15)"], t, w, i,
                    negative_examples=[{"x": 10}])
    assert r.surviving == ["(le (read x) 15)"]
    assert any(x.reason == "negative_example" for x in r.removed)


def test_certify_conjunction_t3():
    from isir.verification.sat_gate.houdini_assembler import certify_conjunction
    w, t, i = _tiny_design()
    ok = certify_conjunction("(le (read x) 15)", t, w, i)
    assert ok["base"] == "unsat" and ok["step"] == "unsat" and ok["certified"] is True
    bad = certify_conjunction("(lt (read x) 8)", t, w, i)
    assert bad["certified"] is False
    assert certify_conjunction(None, t, w, i)["certified"] is False


def test_lemma_bundle_has_provenance_slices_and_removals():
    from isir.verification.sat_gate.houdini_assembler import (
        run_houdini, build_lemma_bundle,
    )
    from isir.verification.sat_gate.hint_pool import HintPool
    from isir.verification.sat_gate.houdini_assembler import snapshot_from_pool

    w, t, i = _tiny_design()
    pool = HintPool(ttl_steps=100)
    h = _hint(1, cube={("x", 1)})
    h.candidate_predicate = "(le (read x) 15)"
    pool.offer(h, 0)
    snap = snapshot_from_pool(pool, 4, epoch=1)
    r = run_houdini(["(le (read x) 15)"], t, w, i)
    b = build_lemma_bundle(r, snap, transitions=t)
    assert b["conjunction"] == "(le (read x) 15)"
    assert b["lemmas"][0]["provenance"] == "CTI_probe_UNSAT"
    assert b["lemmas"][0]["hint_id"] == "h1"
    assert b["slices"] and any("x" in k for k in b["slices"])
    assert b["removed"] == [] and b["inductive"] is True


def test_assemble_and_certify_on_spec():
    from isir.dialects import isir
    from isir.verification.sat_gate.houdini_assembler import assemble_and_certify

    mod = isir.SpecModule(name="hcase")
    mod.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="tick", condition="true",
                                        actions=["(write x (add (read x) 1))"]))
    b = assemble_and_certify(mod, ["(le (read x) 15)"])
    assert b["inductive"] is True
    assert b["cert"]["certified"] is True


def test_should_trigger_houdini_conditions():
    from isir.verification.sat_gate.houdini_assembler import (
        should_trigger_houdini, snapshot_from_pool,
    )
    from isir.verification.sat_gate.hint_pool import HintPool

    pool = HintPool(ttl_steps=100)
    pool.offer(_hint(1), 0)
    snap = snapshot_from_pool(pool, 4, epoch=1)
    assert should_trigger_houdini("park", snap) is True
    assert should_trigger_houdini("forward", snap) is True
    assert should_trigger_houdini("prove_step", snap) is False
    assert should_trigger_houdini(None, snap) is False
    assert should_trigger_houdini("park", snap, support_size=10**6) is False
    assert should_trigger_houdini("park", snap, budget_left=False) is False
    empty = snapshot_from_pool(HintPool(ttl_steps=100), 4, epoch=1)
    assert should_trigger_houdini("park", empty) is False


def test_property_directed_mode_minimizes_and_classic_keeps_maximal():
    from isir.verification.sat_gate.houdini_assembler import run_houdini, entails
    w = {"x": 4}
    t = {"x": "(add (read x) 1)"}
    i = {"x": 0}
    c1 = "(le (read x) 15)"
    c2 = "(eq (read x) (read x))"
    classic = run_houdini([c1, c2], t, w, i, mode="classic_largest")
    assert classic.inductive and len(classic.surviving) == 2
    pd = run_houdini([c1, c2], t, w, i, mode="property_directed", target=c1)
    assert pd.inductive and len(pd.surviving) == 1
    assert entails(pd.survivors_conjunction(), c1, w)
    assert any(r.reason == "property_directed_redundant" for r in pd.removed)


def test_positive_examples_from_spec_and_screen():
    from isir.dialects import isir
    from isir.verification.sat_gate.houdini_assembler import (
        positive_examples_from_spec, sanity_screen,
    )
    mod = isir.SpecModule(name="pe")
    mod.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="tick", condition="true",
                                        actions=["(write x (add (read x) 1))"]))
    ex = positive_examples_from_spec(mod, steps=4)
    assert {"x": 0} in ex and len(ex) >= 2
    assert sanity_screen("(le (read x) 15)", ex) == "PASS"
    assert sanity_screen("(le (read x) 3)", ex) == "FAIL"


def test_run_houdini_ic3_proves_safe_and_rejects_false():
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    from isir.verification.sat_gate.isir_bridge import (
        transitions_of, widths_of, initial_values, always_operand)
    from isir.verification.sat_gate.houdini_assembler import run_houdini_ic3

    m = convert_ast_to_isir_module(parse_isir("examples/counter/counter.isir").module)
    t = transitions_of(m); w = widths_of(m); i = initial_values(m)
    inv = always_operand(m, "counter_bound")
    cands = [inv, "(ge (read count) 0)"]

    r = run_houdini_ic3(t, w, i, f"(not {inv})", cands, max_frames=8)
    assert r["status"] == "safe", r
    assert r["frame_count"] >= 2

    r2 = run_houdini_ic3(t, w, i, "(le (read count) 3)", cands, max_frames=8)
    assert r2["status"] == "counterexample", r2


def test_run_houdini_ic3_does_not_prove_frame_without_init():
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    from isir.verification.sat_gate.isir_bridge import (
        transitions_of, widths_of, initial_values, always_operand)
    from isir.verification.sat_gate.houdini_assembler import run_houdini_ic3
    m = convert_ast_to_isir_module(parse_isir("examples/counter/counter.isir").module)
    t = transitions_of(m); w = widths_of(m); i = initial_values(m)
    inv = always_operand(m, "counter_bound")
    r = run_houdini_ic3(t, w, i, f"(not {inv})", ["(ge (read count) 1)"], max_frames=4)
    assert r["status"] != "safe", r
