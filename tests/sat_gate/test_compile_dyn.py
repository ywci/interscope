# tests/sat_gate/test_compile_dyn.py

from sat_helper import dpll_sat, vars_of
from isir.verification.sat_gate.bitblast import BitBlaster
from isir.verification.sat_gate.compile_dyn import (
    compile_base_entail, compile_ind_step, lower_pred,
)


def test_lower_le_predicate():
    widths = {"count": 4}
    blaster = BitBlaster()
    inv = lower_pred("(le (read count) 8)", blaster, widths)
    base = blaster.symbols.intern("count", 4)
    for c in range(16):
        fixed = {inv: True}
        for i in range(4):
            fixed[base + i] = bool(c >> i & 1)
        unit = [[v if val else -v] for v, val in fixed.items()]
        nvars = vars_of(blaster.cnf.clauses + unit)
        sat = dpll_sat(blaster.cnf.clauses + unit, nvars) is not None
        assert sat == (c <= 8), c


def test_compile_base_entail_unsat_when_init_entails_inv():
    # count=0 init, inv = count <= 8 => Init ∧ ¬Inv is UNSAT
    blaster = compile_base_entail({"count": 0}, "(le (read count) 8)",
                                  {"count": 4})
    nvars = vars_of(blaster.cnf.clauses)
    assert dpll_sat(blaster.cnf.clauses, nvars) is None


def test_compile_base_entail_sat_when_init_violates_inv():
    # count=9 init, inv = count <= 8 => Init ∧ ¬Inv is SAT (a real base violation)
    blaster = compile_base_entail({"count": 9}, "(le (read count) 8)",
                                  {"count": 4})
    nvars = vars_of(blaster.cnf.clauses)
    assert dpll_sat(blaster.cnf.clauses, nvars) is not None


def _sat(blaster):
    nvars = vars_of(blaster.cnf.clauses)
    return dpll_sat(blaster.cnf.clauses, nvars) is not None


def test_ind_step_saturating_invariant_is_inductive():
    # count <= 8 with count' = (count < 8 ? count+1 : count) is inductive
    # (the saturating bound): Inv ∧ T ∧ ¬Inv' is UNSAT.
    blaster = compile_ind_step(
        "(le (read count) 8)",
        {"count": "(ite (lt (read count) 8) (add (read count) 1) (read count))"},
        {"count": 4},
)
    assert not _sat(blaster)


def test_ind_step_non_inductive_has_cti():
    # count <= 7 with count' = count + 1: at count=7 the next state is 8 > 7,
    # so Inv ∧ T ∧ ¬Inv' is SAT (a CTI).
    blaster = compile_ind_step(
        "(le (read count) 7)",
        {"count": "(add (read count) 1)"},
        {"count": 4},
)
    assert _sat(blaster)


def test_nary_and_or_pred():
    widths = {"x": 1, "y": 1, "z": 1}
    b = BitBlaster()
    inv = lower_pred("(and (read x) (read y) (read z))", b, widths)
    bx = b.symbols.intern("x", 1)
    by = b.symbols.intern("y", 1)
    bz = b.symbols.intern("z", 1)
    for xv, yv, zv in [(0, 0, 0), (1, 1, 0), (1, 1, 1)]:
        fixed = {inv: True, bx: bool(xv), by: bool(yv), bz: bool(zv)}
        unit = [[v if val else -v] for v, val in fixed.items()]
        nvars = vars_of(b.cnf.clauses + unit)
        assert (dpll_sat(b.cnf.clauses + unit, nvars) is not None) == (xv and yv and zv)
    # single-arg and is identity
    b2 = BitBlaster()
    inv2 = lower_pred("(and (read x))", b2, widths)
    assert inv2 == b2.symbols.intern("x", 1)


def test_add_mixed_widths_compiles():
    from isir.verification.sat_gate.compile_dyn import lower_term
    widths = {"a2": 2, "b4": 4}
    b = BitBlaster()
    bits = lower_term("(add (read a2) (read b4))", b, widths)
    # result width is max(2, 4) = 4, no width-assert crash
    assert len(bits) == 4


def test_min_max_lower():
    from isir.verification.sat_gate.compile_dyn import lower_term
    widths = {"a": 3, "b": 3}
    b = BitBlaster()
    mn = lower_term("(min (read a) (read b))", b, widths)
    mx = lower_term("(max (read a) (read b))", b, widths)
    assert len(mn) == 3 and len(mx) == 3


def test_slice_out_of_bounds_raises():
    from isir.verification.sat_gate.compile_dyn import lower_term
    from isir.verification.sat_gate.bitblast import BitBlaster
    import pytest
    b = BitBlaster()
    with pytest.raises(ValueError):
        lower_term("(slice (read x) 5 0)", b, {"x": 4})   # hi=5 >= width 4
    with pytest.raises(ValueError):
        lower_term("(slice (read x) 1 3)", b, {"x": 4})   # lo > hi


def test_lte_predicate_alias_matches_le():
    from isir.verification.sat_gate.compile_dyn import lower_pred
    widths = {"count": 4}
    for a, b in ((0, 8), (8, 8), (9, 8)):
        bl1 = BitBlaster()
        p1 = lower_pred(f"(lte (read count) {b})", bl1, widths)
        base1 = bl1.symbols.intern("count", 4)
        unit = [[p1]] + [[base1 + i if (a >> i) & 1 else -(base1 + i)]
                         for i in range(4)]
        assert (dpll_sat(bl1.cnf.clauses + unit, vars_of(unit)) is not None) \
            == (a <= b)


def test_transition_term_wider_than_signal_is_resized():
    # a 2-bit signal with a next-state term that lowers to 3 bits
    # (the constant 4 needs 3 bits) used to trip blast_eq width mismatch.
    from isir.verification.sat_gate.compile_dyn import compile_transitions
    blaster, pm = compile_transitions({"a": "(add (read a) 4)"}, {"a": 2})
    a = blaster.symbols.intern("a", 2)
    ap = blaster.symbols.intern(pm["a"], 2)
    # a=1 -> a' = (1+4) mod 4 = 1
    unit = [[a + i if (1 >> i) & 1 else -(a + i)] for i in range(2)] \
        + [[ap + i if (1 >> i) & 1 else -(ap + i)] for i in range(2)]
    assert dpll_sat(blaster.cnf.clauses + unit, vars_of(unit)) is not None
    # a=1 with a'=2 must be UNSAT
    bad = [[a + i if (1 >> i) & 1 else -(a + i)] for i in range(2)] \
        + [[ap + i if (2 >> i) & 1 else -(ap + i)] for i in range(2)]
    assert dpll_sat(blaster.cnf.clauses + bad, vars_of(bad)) is None


def test_mod_pow2_lowering():
    widths = {"a": 4}
    blaster = BitBlaster()
    inv = lower_pred("(eq (mod (read a) 2) 0)", blaster, widths)
    base = blaster.symbols.intern("a", 4)
    for c in range(16):
        unit = [[inv]] + [[base + i if (c >> i) & 1 else -(base + i)]
                          for i in range(4)]
        sat = dpll_sat(blaster.cnf.clauses + unit, vars_of(unit)) is not None
        assert sat == (c % 2 == 0), c


def test_mul_wide_lowering():
    """mul is wide (wa + wb bits) and (mul (slice a 9 2) 4) does not wrap."""
    from isir.verification.sat_gate.compile_dyn import lower_term
    widths = {"a": 10}
    blaster = BitBlaster()
    bits = lower_term("(mul (slice (read a) 9 2) 4)", blaster, widths)
    assert len(bits) == 11  # slice 8 bits + literal 4 (3 bits)
    base = blaster.symbols.intern("a", 10)
    for val in (0, 1, 5, 255):
        a_val = val << 2
        expected = val * 4
        fixed = {}
        for i in range(10):
            fixed[base + i] = bool(a_val >> i & 1)
        for i in range(11):
            fixed[bits[i]] = bool(expected >> i & 1)
        unit = [[v if f else -v] for v, f in fixed.items()]
        assert dpll_sat(blaster.cnf.clauses + unit, vars_of(unit)) is not None
        # wrong value (the old 8-bit-truncated result) must be UNSAT
        wrong = expected & 0xFF if expected < 256 else (expected & 0xFF)
        if wrong == expected:
            continue
        bad = dict(fixed)
        for i in range(11):
            bad[bits[i]] = bool(wrong >> i & 1)
        unit2 = [[v if f else -v] for v, f in bad.items()]
        assert dpll_sat(blaster.cnf.clauses + unit2, vars_of(unit2)) is None
