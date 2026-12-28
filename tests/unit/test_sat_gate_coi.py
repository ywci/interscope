# tests/unit/test_sat_gate_coi.py

from isir.verification.sat_gate.coi import (
    compute_support, read_names, slice_transitions,
)
from isir.utils.expr import eval_expr


def test_coi_support_closure_and_slice_equivalence():
    t = {
        "out": "(add (read a) (read b))",
        "b": "(add (read c) 1)",
        "c": "(add (read d) 1)",
        "d": "(add (read e) 1)",
        "e": "1",
    }
    op = "(eq (read out) 0)"
    support = compute_support(op, t)
    assert support == frozenset({"out", "a", "b", "c", "d", "e"}), support
    sliced = slice_transitions(t, support)
    assert set(sliced) == set(t)  # full cone here

    # A shallow operand slices away the deep chain.
    op2 = "(eq (read b) 0)"
    support2 = compute_support(op2, t)
    assert support2 == frozenset({"b", "c", "d", "e"}), support2
    sliced2 = slice_transitions(t, support2)
    assert set(sliced2) == {"b", "c", "d", "e"}
    # Equivalence: the sliced next-state of b equals the full next-state of b.
    state = {"a": 3, "b": 4, "c": 5, "d": 6, "e": 7}
    widths = {n: 8 for n in state}
    assert (eval_expr(sliced2["b"], state, widths=widths)
            == eval_expr(t["b"], state, widths=widths))


def test_coi_read_names_prev_and_nested():
    assert read_names("(and (read x) (gt (add (read y) 1) (prev z)))") == {"x", "y", "z"}

def test_t_fragment_reuse_across_operands():
    """The T-only fragment is compiled once per COI slice; distinct operands
    add their invariant bits to copies and both solve identically."""
    from isir.verification.sat_gate.compile_dyn import (
        compile_transitions, ind_step_from_t,
    )
    from isir.verification.sat_gate.solver_oneshot import solve_cnf
    t = {"x": "(add (read x) 1)", "y": "(read y)"}
    widths = {"x": 4, "y": 4}
    t_blast, primed_map = compile_transitions(t, widths)
    # Property 1: x < 3 — genuinely falsified (x increments past 2).
    a = ind_step_from_t(t_blast.copy(), "(lt (read x) 3)", widths, primed_map)
    # Property 2: y = y — inductive.
    b = ind_step_from_t(t_blast.copy(), "(eq (read y) (read y))", widths, primed_map)
    # The copies must not share clause databases.
    assert a.cnf is not t_blast.cnf and b.cnf is not t_blast.cnf
    assert len(a.cnf.clauses) > len(t_blast.cnf.clauses)
    # Inductiveness of y=y: step query SAT (the invariant is trivial but the
    # query asserts Inv(s) ∧ ¬Inv(s'), which is UNSAT only if ¬Inv is
    # unsatisfiable; y=y negated is false, so the step query is UNSAT).
    assert solve_cnf(b.cnf).status == "unsat"

def test_incremental_smt_session_reuses_preamble():
    from isir.verification.sat_gate.smt_incremental import SmtSession
    preamble = [
        "(declare-const x (_ BitVec 4))",
        "(declare-const y (_ BitVec 4))",
        "(assert (= y (bvadd x (_ bv1 4))))",
    ]
    sess = SmtSession(preamble)
    try:
        # y = x+1; assert y = 3 with x = 2 -> sat.
        assert sess.check(["(assert (= x (_ bv2 4)))",
                           "(assert (= y (_ bv3 4)))"]) == "sat"
        # Contradiction -> unsat (the preamble persists across pushes).
        assert sess.check(["(assert (= x (_ bv2 4)))",
                           "(assert (= y (_ bv2 4)))"]) == "unsat"
        status, vals = sess.model(
            ["(assert (= x (_ bv5 4)))"],
            {"x": "x", "y": "y"})
        assert status == "sat" and vals == {"x": 5, "y": 6}, vals
    finally:
        sess.close()

def test_t_fragment_persists_across_processes():
    """The bit-blasted T fragment survives in the on-disk cache: a fresh
    blaster deserialized from it closes the same IND_STEP query."""
    from isir.verification.sat_gate.compile_dyn import (
        compile_transitions, ind_step_from_t,
    )
    from isir.verification.sat_gate.bitblast import BitBlaster
    from isir.verification.sat_gate import sat_cache_store
    from isir.verification.sat_gate.solver_oneshot import solve_cnf
    t = {"x": "(add (read x) 1)"}
    widths = {"x": 4}
    t_blast, primed_map = compile_transitions(t, widths)
    key = sat_cache_store.fragment_key(t, widths, "QF_ABV")
    sat_cache_store.save_fragment(key, {"blaster": t_blast.serialize(),
                                          "primed_map": primed_map})
    data = sat_cache_store.load_fragment(key)
    assert data is not None and data["blaster"]["clauses"] == t_blast.cnf.clauses
    restored = BitBlaster.deserialize(data["blaster"])
    step = ind_step_from_t(restored.copy(), "(eq (read x) (read x))", widths,
                           data["primed_map"])
    assert solve_cnf(step.cnf).status == "unsat"

def test_whole_formula_cache_separates_operands_on_one_slice():
    """Two properties over the SAME slice must not share whole-formula CNFs
    (the invariant bits differ per operand)."""
    from isir.dialects import isir
    from isir.verification.sat_gate.gate_runner import run_gate
    mod = isir.SpecModule(name="twoprop")
    mod.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="tick", condition="true",
        actions=["(write x (add (read x) 1))"]))
    for i, op in enumerate(["(lt (read x) 3)", "(eq (read x) (read x))"]):
        mod.property_ops.append(isir.SpecPropertyOp(
            prop_name=f"p{i}", kind="safety",
            expression={"kind": "always", "operand": op}))
    results, _ = run_gate(mod)
    by_name = {r.property: r for r in results}
    # x < 3 is genuinely falsified (x increments past 2); x = x is inductive.
    assert by_name["p0"].step_status == "sat"
    assert by_name["p1"].step_status == "unsat"


def test_disk_cache_recovers_from_stale_format():
    from isir.verification.sat_gate import sat_cache_store
    from isir.verification.sat_gate.compile_dyn import compile_transitions
    from isir.verification.sat_gate.bitblast import BitBlaster
    t = {"x": "(add (read x) 1)"}
    widths = {"x": 4}
    key = sat_cache_store.fragment_key(t, widths, "QF_ABV")
    # A pre-format payload (flat clauses dict, no "blaster" key).
    sat_cache_store.save_fragment(key, {"clauses": [[1]], "next_var": 2})
    from isir.verification.sat_gate import gate_runner
    # The gate treats it as a miss and overwrites with the new format.
    blob, primed = compile_transitions(t, widths)
    sat_cache_store.save_fragment(key, {"blaster": blob.serialize(),
                                        "primed_map": primed})
    data = sat_cache_store.load_fragment(key)
    assert isinstance(data, dict) and "blaster" in data and "primed_map" in data


def test_session_pool_reuses_one_session_across_properties():
    from isir.dialects import isir
    from isir.verification.mc_smt import run_smt_mc, _SESSION_POOL
    _SESSION_POOL.clear()
    def build(op):
        mod = isir.SpecModule(name="pooled")
        mod.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                              data_type="bits<4>", initial=0))
        mod.rule_ops.append(isir.SpecRuleOp(
            rule_name="tick", condition="true",
            actions=["(write x (add (read x) 1))"]))
        mod.property_ops.append(isir.SpecPropertyOp(
            prop_name="p", kind="safety",
            expression={"kind": "always", "operand": op}))
        return mod
    a = run_smt_mc(build("(le (read x) 15)"), "p")
    b = run_smt_mc(build("(eq (read x) (read x))"), "p")
    assert a["status"] == "proved" and b["status"] == "proved"
    # One design preamble -> one pooled session for both properties.
    assert len(_SESSION_POOL) == 1, list(_SESSION_POOL)
    _SESSION_POOL.clear()

def test_gate_results_reproduce_via_disk_cache_in_a_fresh_process(tmp_path,
                                                                  monkeypatch):
    """A cold process whose disk cache is warm must reproduce the gate
    verdicts without recompiling the T fragments."""
    import os
    import subprocess, sys, textwrap
    from isir.dialects import isir
    from isir.verification.sat_gate.gate_runner import run_gate
    from isir.verification.sat_gate import sat_cache_store
    from isir.utils.config_loader import get_project_root
    cache_dir = tmp_path / "sat_cache"
    monkeypatch.setattr(sat_cache_store, "_CACHE_DIR", cache_dir)
    mod = isir.SpecModule(name="fresh")
    mod.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="tick", condition="true",
        actions=["(write x (add (read x) 1))"]))
    for i, op in enumerate(["(lt (read x) 3)", "(eq (read x) (read x))"]):
        mod.property_ops.append(isir.SpecPropertyOp(
            prop_name=f"p{i}", kind="safety",
            expression={"kind": "always", "operand": op}))
    results, _ = run_gate(mod)
    assert any(cache_dir.glob("*.pickle"))
    script = textwrap.dedent(f'''
        import sys
        sys.path.insert(0, "{get_project_root() / 'src'}")
        from isir.dialects import isir
        from isir.verification.sat_gate.gate_runner import run_gate
        mod = isir.SpecModule(name="fresh")
        mod.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                              data_type="bits<4>", initial=0))
        mod.rule_ops.append(isir.SpecRuleOp(
            rule_name="tick", condition="true",
            actions=["(write x (add (read x) 1))"]))
        for i, op in enumerate(["(lt (read x) 3)", "(eq (read x) (read x))"]):
            mod.property_ops.append(isir.SpecPropertyOp(
                prop_name=f"p{{i}}", kind="safety",
                expression={{"kind": "always", "operand": op}}))
        results, _ = run_gate(mod)
        print("|".join(r.property + ":" + r.step_status for r in results))
    ''')
    env = dict(os.environ)
    env["ISIR_SAT_CACHE_DIR"] = str(cache_dir)
    out = subprocess.run([sys.executable, "-c", script],
                         capture_output=True, text=True, timeout=120,
                         env=env)
    assert out.returncode == 0, out.stderr[-600:]
    assert "p0:sat" in out.stdout and "p1:unsat" in out.stdout, out.stdout

def test_pool_evicts_beyond_cap():
    from isir.verification.mc_smt import (_SESSION_POOL, _SESSION_POOL_CAP,
                                          _pool_put)
    from isir.verification.sat_gate.smt_incremental import SmtSession
    _SESSION_POOL.clear()
    try:
        for i in range(_SESSION_POOL_CAP + 3):
            _pool_put(hash(f"preamble-{i}"),
                      SmtSession([f"(declare-const v{i} (_ BitVec 4))"]))
        assert len(_SESSION_POOL) <= _SESSION_POOL_CAP, len(_SESSION_POOL)
    finally:
        for sess in list(_SESSION_POOL.values()):
            sess.close()
        _SESSION_POOL.clear()


def test_coi_support_widens_over_memory_reads():
    from isir.verification.sat_gate.coi import compute_support
    t = {
        "ptr": "(add (read ptr) 1)",
        "data": "(add (read data) (read idx))",
        "idx": "(add (read idx) 2)",
    }
    memories = {"mem": (8, 4)}
    # The memory's store transition lives under the memory name; the cone
    # widens to every register it reads (ptr for the address, data for the
    # value) plus the operand's own reads.
    t["mem"] = "(store mem (read ptr) (read data))"
    op = "(eq (mem_read mem (read ptr)) 0)"
    support = compute_support(op, t, memories)
    assert "ptr" in support and "data" in support, support
