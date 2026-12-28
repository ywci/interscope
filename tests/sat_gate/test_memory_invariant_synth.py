# tests/sat_gate/test_memory_invariant_synth.py

from isir.dialects import isir
from isir.verification.sat_gate.isir_bridge import (
    memories_of, memory_transitions_of, transitions_of, widths_of,
)
from isir.verification.sat_gate.memory_invariant_synth import (
    consecution_unsat, is_inductive,
)


def _memfifo():
    mod = isir.SpecModule(name="memfifo_synth")
    mod.state_ops.append(isir.SpecStateOp(state_name="wptr", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(
        state_name="m", kind="memory",
        data_type={"type": "memory", "elem": "bits<8>", "depth": 16}))
    mod.rule_ops.append(isir.SpecRuleOp(
        rule_name="push", condition="(lt (read wptr) 15)",
        actions=["(write wptr (add (read wptr) 1))",
                 "(mem_write m (read wptr) 255)"]))
    return mod


def _sys():
    mod = _memfifo()
    return (transitions_of(mod), memory_transitions_of(mod), widths_of(mod),
            memories_of(mod))


def test_consecution_unsat_for_inductive_premise():
    tr, mt, w, mm = _sys()
    inv = "(le (read wptr) 15)"
    assert consecution_unsat(inv, inv, tr, mt, w, mm) is True
    assert is_inductive(inv, tr, mt, w, mm) is True


def test_consecution_sat_when_candidate_not_preserved():
    tr, mt, w, mm = _sys()
    # 'true' does not imply the bound: a state with wptr=8 transitions to 9.
    assert consecution_unsat("true", "(le (read wptr) 7)", tr, mt, w, mm) is False


def test_parse_model_values_positional():
    from isir.verification.sat_gate.smt_encode import _parse_model_values
    out = ("sat\n((a #x0003) (b #b101) ((select m i) #b1) "
           "((select m (add i 1)) #x0002))\n")
    assert _parse_model_values(out) == [3, 5, 1, 2]
