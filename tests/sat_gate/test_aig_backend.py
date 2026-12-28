# tests/sat_gate/test_aig_backend.py

import shutil
import pytest

from isir.parser.parser import parse_isir
from isir.lowering.ast_to_isir import convert_ast_to_isir_module
from isir.verification.sat_gate.isir_bridge import (
    always_operand, transitions_of, widths_of, initial_values,
)
from isir.verification.sat_gate.compile_dyn import compile_base_entail, compile_ind_step
from isir.verification.sat_gate.solver_oneshot import solve_cnf
from isir.verification.sat_gate.aig_backend import (
    cnf_to_aiger, sat_via_abc, base_entail_aig, ind_step_aig,
)
from isir.verification.sat_gate.gate_runner import run_gate
from isir.verification.sat_gate.gate_config import GateConfig
from isir.verification.sat_gate.policy import EvidenceAction


def _load(name):
    return convert_ast_to_isir_module(parse_isir(f"examples/{name}/{name}.isir").module)


@pytest.mark.skipif(not shutil.which("yosys-abc"), reason="yosys-abc not installed")
def test_aig_agrees_with_cnf():
    m = _load("counter")
    w = widths_of(m); t = transitions_of(m); init = initial_values(m)
    for p in getattr(m, "property_ops", []):
        inv = always_operand(m, p.prop_name)
        if not inv:
            continue
        assert base_entail_aig(init, inv, w) == \
            solve_cnf(compile_base_entail(init, inv, w).cnf).status
        assert ind_step_aig(inv, t, w) == \
            solve_cnf(compile_ind_step(inv, t, w).cnf).status


@pytest.mark.skipif(not shutil.which("yosys-abc"), reason="yosys-abc not installed")
def test_aig_gate_matches_cnf_prove_step():
    m = _load("counter")
    r_cnf, _ = run_gate(m)
    r_aig, _ = run_gate(m, config=GateConfig(aig_backend_enabled=True))
    by_name = {r.property: r for r in r_aig}
    for r in r_cnf:
        aig_row = by_name[r.property]
        # same verdicts and same disposition (CNF DRAT certifies the AIG verdict)
        assert aig_row.base_status == r.base_status
        assert aig_row.step_status == r.step_status
        assert aig_row.evidence_action is r.evidence_action
        assert aig_row.certified == r.certified


def test_cnf_to_aiger_roundtrip_shape():
    # trivial CNF: two clauses (x1) and (x2) -> AND(x1, x2) -> SAT via shape
    from isir.verification.sat_gate.bitblast import CNF
    c = CNF()
    c.clauses = [[1], [2]]
    c.next_var = 3
    aig = cnf_to_aiger(c)
    assert aig.startswith(b"aig ")


def test_aig_houdini_agrees_and_uncertified():
    import shutil
    if not shutil.which("yosys-abc"):
        pytest.skip("yosys-abc not installed")
    from isir.verification.sat_gate.houdini_assembler import run_houdini, certify_conjunction

    m = _load("counter_pair")
    w = widths_of(m); t = transitions_of(m); init = initial_values(m)
    cands = [always_operand(m, p.prop_name)
             for p in getattr(m, "property_ops", []) if always_operand(m, p.prop_name)]
    r_cnf = run_houdini(cands, t, w, init)
    r_aig = run_houdini(cands, t, w, init, use_aig=True)
    assert r_aig.inductive == r_cnf.inductive
    assert sorted(r_aig.surviving) == sorted(r_cnf.surviving)
    # AIG verdicts agree; the CNF (built alongside) still provides the DRAT
    # certificate, so certification succeeds in AIG mode too.
    if r_cnf.survivors_conjunction():
        ca = certify_conjunction(r_cnf.survivors_conjunction(), t, w, init, use_aig=True)
        cc = certify_conjunction(r_cnf.survivors_conjunction(), t, w, init)
        assert ca["base"] == cc["base"] and ca["step"] == cc["step"]
        assert ca["certified"] == cc["certified"]


def test_direct_aig_agrees_and_smaller():
    if not shutil.which("yosys-abc"):
        pytest.skip("yosys-abc not installed")
    from isir.verification.sat_gate.compile_dyn import compile_ind_step
    from isir.verification.sat_gate.aig_backend import sat_via_abc, cnf_to_aiger

    m = _load("counter")
    w = widths_of(m); t = transitions_of(m)
    inv = always_operand(m, getattr(m, "property_ops", [])[0].prop_name)
    blaster = compile_ind_step(inv, t, w)
    cnf_status = solve_cnf(blaster.cnf).status
    direct = blaster.to_aiger()
    assert sat_via_abc(direct) == cnf_status
    # direct AIG is strictly smaller than the CNF->AIG round-trip
    def M(aig):
        return int(aig.decode("latin1").splitlines()[0].split()[1])
    assert M(direct) < M(cnf_to_aiger(blaster.cnf))


def test_aig_houdini_implied_by_aig_gating(monkeypatch):
    # AIG-based Houdini is implied by aig_backend_enabled (no separate toggle).
    from isir.verification.sat_gate.gate_runner import apply_houdini_to_rows
    from isir.verification.sat_gate.gate_config import GateConfig
    from isir.verification.sat_gate.policy import EvidenceAction
    import isir.verification.sat_gate.houdini_assembler as ha

    def run_with(aig_on):
        m = _load("counter_pair")
        rows, _ = run_gate(m)
        for r in rows:
            r.evidence_action = EvidenceAction.FORWARD
        cands = [always_operand(m, p.prop_name)
                 for p in getattr(m, "property_ops", [])
                 if always_operand(m, p.prop_name)]
        seen = {}
        real = ha.run_houdini
        def cap(*a, **k):
            seen["use_aig"] = k.get("use_aig")
            return real(*a, **k)
        monkeypatch.setattr(ha, "run_houdini", cap)
        apply_houdini_to_rows(rows, m, cands, config=GateConfig(aig_backend_enabled=aig_on))
        return seen.get("use_aig")

    assert run_with(True) is True      # gating AIG -> Houdini AIG (implied)
    assert run_with(False) is False    # gating CNF -> Houdini CNF


def test_sat_via_aig_prefers_ric3():
    import shutil
    from isir.verification.sat_gate.aig_backend import sat_via_aig, _ric3_binary
    if not shutil.which("yosys-abc"):
        pytest.skip("yosys-abc not installed")
    m = _load("counter")
    w = widths_of(m); t = transitions_of(m)
    inv = always_operand(m, getattr(m, "property_ops", [])[0].prop_name)
    blaster = compile_ind_step(inv, t, w)
    with pytest.warns(DeprecationWarning):
        aig_status = sat_via_aig(blaster.to_aiger())
    assert aig_status == solve_cnf(blaster.cnf).status
    if _ric3_binary():
        # rIC3 present: it must be the chosen path (not the ABC fallback)
        from isir.verification.sat_gate.aig_backend import sat_via_ric3
        assert sat_via_ric3(blaster.to_aiger()) == solve_cnf(blaster.cnf).status


def test_sequential_aiger_state_is_latches():
    from isir.verification.sat_gate.aig_backend import sequential_aiger
    m = _load("counter")
    w = widths_of(m); t = transitions_of(m)
    inv = always_operand(m, "counter_bound")
    aig, I, L, latch_syms = sequential_aiger(t, w, inv)
    hdr = aig.decode("latin1").splitlines()[0]
    assert hdr.startswith("aig ")
    # 5 state bits (count=4 + overflow_flag=1) -> 5 latches, no async2sync
    assert L == 5 and I >= 1
    # the AIGER must carry the latches in its header
    fields = hdr.split()
    assert int(fields[3]) == L   # L in "aig M I L O A ..."
    assert int(fields[2]) == I   # I


def test_mine_isir_invariants_translates_latch_names():
    import shutil
    if not shutil.which("yosys-abc"):
        pytest.skip("yosys-abc not installed")
    from isir.verification.sat_gate.aig_backend import mine_isir_invariants
    m = _load("counter")
    w = widths_of(m); t = transitions_of(m)
    inv = always_operand(m, "no_overflow_when_not_full")
    cands = mine_isir_invariants(t, w, inv)
    # .ilb is "lo4" (overflow_flag), so the candidate must reference overflow_flag,
    # not count (the previous bug mapped column 0 -> count[0]).
    assert any("overflow_flag" in c for c in cands)
    assert not any("count" in c for c in cands)


def test_sequential_aiger_latch_order_follows_state_names():
    from isir.verification.sat_gate.aig_backend import sequential_aiger
    from isir.verification.sat_gate import aiger as A

    # lowering a first interns c (via (read c)) before its own turn.
    t = {"a": "(not (read c))", "b": "(read a)", "c": "(read b)"}
    w = {"a": 1, "b": 1, "c": 1}
    aig, I, L, latch_syms = sequential_aiger(t, w, "(eq (read a) 1)")
    assert latch_syms == [("a", 0), ("b", 0), ("c", 0)]

    net = A.parse(aig)
    nv = net["M"]
    val = [False] * (nv + 1)

    def g(l):
        if l == 0:
            return False
        if l == 1:
            return True
        v = l >> 1
        return (not val[v]) if (l & 1) else val[v]

    for out, r0, r1 in net["ands"]:
        val[out >> 1] = g(r0) and g(r1)
    # all-zero initial state -> next state: a'=1, b'=0, c'=0
    assert [g(x) for x in net["latch_next"]] == [True, False, False]
