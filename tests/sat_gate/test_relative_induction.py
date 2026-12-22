# tests/sat_gate/test_relative_induction.py
"""B1: COI support slicing, dependency graph, and relative-induction schedule."""

from isir.verification.sat_gate.relative_induction import (
    build_dependency_graph, schedule, sliced_transitions,
)


def _transitions():
    # x depends on y; y and z are independent; target reads x and z.
    return {"x": "(read y)", "y": "(add (read y) 1)", "z": "(read z)"}


def test_support_and_dependency_graph():
    cands = {"cx": "(read x)", "cz": "(read z)"}
    g = build_dependency_graph(cands, "(and (read x) (read z))", _transitions())
    # cx depends on candidates reading its support {x, y}: cx (excluded, self) /
    # no candidate reads y -> cx has no deps; cz reads z only.
    assert set(g.supports["cx"]) == {"x", "y"}
    assert g.dependencies_of("cx") == frozenset()
    assert g.dependencies_of("target") == frozenset()
    g2 = build_dependency_graph({"cy": "(read y)", "cord": "(read z)"},
                                "(read x)", _transitions())
    # cx-like candidate reading x depends on cy (whose predicate reads y ∈ support(x)).
    g3 = build_dependency_graph({"c1": "(read x)", "c2": "(read y)"},
                                None, _transitions())
    assert "c2" in g3.dependencies_of("c1")


def test_schedule_layers_and_independence():
    g = build_dependency_graph({"c1": "(read x)", "c2": "(read y)",
                                "c3": "(read z)"}, None, _transitions())
    layers = schedule(g)
    flat = [n for layer in layers for n in layer]
    assert sorted(flat) == ["c1", "c2", "c3"]
    # every dependency appears strictly earlier (unless cyclic, then same layer)
    pos = {n: i for i, layer in enumerate(layers) for n in layer}
    for n in g.nodes:
        for d in g.dependencies_of(n):
            assert pos[d] <= pos[n]
    # c2 and c3 are independent -> same wave
    assert pos["c2"] == pos["c3"]
    assert pos["c2"] < pos["c1"]


def test_sliced_transitions_uses_support():
    g = build_dependency_graph({"c1": "(read x)"}, None, _transitions())
    sliced = sliced_transitions("c1", g, _transitions())
    assert set(sliced) == {"x", "y"}
    assert "z" not in sliced


def test_local_relative_induction_with_support_strengthening():
    from isir.verification.sat_gate.relative_induction import (
        check_local_relative_induction, check_relative_induction_schedule,
        build_dependency_graph,
    )

    w = {"x": 4}
    t = {"x": "(add (read x) 1)"}
    # without support: x<=7 -> x+1 <= 8 violates x<=7
    r0 = check_local_relative_induction("(le (read x) 7)", [], t, w)
    assert r0.status == "sat"
    # with the strengthening x<=6, x'<=7 holds
    r1 = check_local_relative_induction("(le (read x) 7)", ["(le (read x) 6)"], t, w)
    assert r1.status == "unsat" and r1.inductive is True

    preds = {"c1": "(le (read x) 7)", "c2": "(le (read x) 6)"}
    g = build_dependency_graph(preds, None, t)
    out = check_relative_induction_schedule(g, preds, t, w)
    assert {r.candidate for r in out} == {"(le (read x) 7)", "(le (read x) 6)"}


def test_positive_example_screen_rejects_vacuous_fragment():
    from isir.verification.sat_gate.relative_induction import (
        check_local_relative_induction, apply_positive_example_screen,
    )
    w = {"x": 4}
    t = {"x": "(add (read x) 1)"}
    r = check_local_relative_induction("(le (read x) 15)", [], t, w)
    assert r.status == "unsat"
    apply_positive_example_screen([r], [{"x": 0}, {"x": 5}], w)
    assert r.screen == "PASS" and r.status == "unsat"
    r2 = check_local_relative_induction("(eq (read x) 0)", [], t, w)
    apply_positive_example_screen([r2], [{"x": 7}], w)
    assert r2.screen == "FAIL" and r2.status == "unknown"


def test_compose_and_certify_requires_full_t3():
    from isir.verification.sat_gate.relative_induction import (
        check_local_relative_induction, apply_positive_example_screen,
        compose_and_certify,
    )
    w = {"x": 4}
    t = {"x": "(add (read x) 1)"}
    results = [check_local_relative_induction(c, [], t, w)
               for c in ("(le (read x) 15)",)]
    apply_positive_example_screen(results, [{"x": 0}], w)
    out = compose_and_certify(results, t, w, {"x": 0})
    assert out["conjunction"] == "(le (read x) 15)"
    assert out["certified"] is True
    assert out["cert"]["base"] == "unsat" and out["cert"]["step"] == "unsat"


def test_local_check_memoization_and_cache_hit():
    from isir.verification.sat_gate.relative_induction import (
        check_local_relative_induction, clear_local_cache,
    )
    clear_local_cache()
    w = {"x": 4}
    t = {"x": "(add (read x) 1)"}
    a = check_local_relative_induction("(le (read x) 7)", ["(le (read x) 6)"], t, w)
    assert a.cache_hit is False
    b = check_local_relative_induction("(le (read x) 7)", ["(le (read x) 6)"], t, w)
    assert b.cache_hit is True and b.status == a.status
    c = check_local_relative_induction("(le (read x) 7)", ["(le (read x) 6)"],
                                       {"x": "(add (read x) 2)"}, w)
    assert c.cache_hit is False


def test_memory_local_relative_induction_uses_smt_arrays():
    from isir.dialects import isir
    from isir.verification.sat_gate.isir_bridge import (
        widths_of, transitions_of, memories_of, memory_transitions_of,
    )
    from isir.verification.sat_gate.relative_induction import (
        check_local_relative_induction_memory,
    )
    mod = isir.SpecModule(name="memri")
    mod.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                          data_type="bits<2>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(state_name="m", kind="memory",
                                          data_type="memory(bits<4>, 2)"))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="r", condition="true",
                                        actions=["(write x (add (read x) 1))",
                                                 "(mem_write m (read x) (read x))"]))
    r = check_local_relative_induction_memory(
        "(le (read x) 3)", [], transitions_of(mod), memory_transitions_of(mod),
        widths_of(mod), memories_of(mod))
    assert r.status == "unsat", r.status


def test_local_check_extracts_failed_assumption_core():
    from isir.verification.sat_gate.relative_induction import (
        check_local_relative_induction, clear_local_cache,
    )
    clear_local_cache()
    w = {"x": 4}
    t = {"x": "(add (read x) 1)"}
    r = check_local_relative_induction("(le (read x) 7)", ["(le (read x) 6)"], t, w)
    assert r.status == "unsat"
    assert "(le (read x) 6)" in r.core and "(le (read x) 7)" in r.core
    r2 = check_local_relative_induction("(le (read x) 7)", [], t, w)
    assert r2.status == "sat" and r2.core == []


def test_schedule_budget_and_max_slices():
    from isir.verification.sat_gate.relative_induction import (
        build_dependency_graph, check_relative_induction_schedule,
    )
    w = {"x": 4}
    t = {"x": "(add (read x) 1)"}
    preds = {"c1": "(le (read x) 15)", "c2": "(le (read x) 14)"}
    g = build_dependency_graph(preds, None, t)
    allr = check_relative_induction_schedule(g, preds, t, w)
    assert len(allr) == 2
    one = check_relative_induction_schedule(g, preds, t, w, local_check_budget=1)
    assert len(one) == 1
    layer1 = check_relative_induction_schedule(g, preds, t, w,
                                               max_slices_per_obligation=1)
    assert len(layer1) == 2  # both candidates are in the only layer (independent)
