# tests/unit/test_koika_builtin_proofs.py
#
# The ALU built-in proof scripts were removed from `KoikaProver` and replaced
# by `Admitted. (* placeholder *)` theorems emitted at lowering time
# (`isir_to_koika`); the accessors that returned the scripts no longer exist.
# These tests pin the NEW contract: the placeholder theorems are emitted for
# the ALU-style obligations, the accessors are gone, and proof-script hygiene
# for generated scripts is covered by the auto-patcher/tactic-modernizer
# tests.

import pytest
from isir.dialects import isir
from isir.lowering.isir_to_koika import convert
from isir.verification.proof.koika.prover import KoikaProver


def _alu_style_module():
    mod = isir.SpecModule(name="alu_builtin")
    mod.inputs.append(isir.Interface(name="a", direction="input", data_type="bits<8>"))
    mod.inputs.append(isir.Interface(name="b", direction="input", data_type="bits<8>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="result", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(state_name="zero_flag", kind="register",
                                          data_type="bool", initial=False))
    mod.state_ops.append(isir.SpecStateOp(state_name="overflow_flag", kind="register",
                                          data_type="bool", initial=False))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="zero_flag_correct", kind="safety",
        expression={"kind": "always",
                    "operand": "(eq (read zero_flag) (eq (read result) 0))"}))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="overflow_implies_result_neq_sum", kind="safety",
        expression={"kind": "always",
                    "operand": "(implies (read overflow_flag) "
                               "(neq (read result) (add (read a) (read b))))"}))
    mod.proof_obligations = [
        {"property": "zero_flag_correct", "engine": "theorem_proving", "backend": "koika"},
        {"property": "overflow_implies_result_neq_sum",
         "engine": "theorem_proving", "backend": "koika"},
    ]
    return mod


def test_placeholder_theorems_emitted_for_alu_obligations():
    """The ALU-style obligations lower to Admitted placeholder theorems."""
    out = convert(_alu_style_module())
    text = out.coq_source if hasattr(out, "coq_source") else str(out)
    for thm in ("zero_flag_correct_proved", "overflow_implies_result_neq_sum_proved"):
        assert f"Theorem {thm} :" in text, f"{thm} not emitted"
    assert text.count("Admitted.  (* placeholder") >= 2


def test_builtin_proof_accessors_are_removed():
    """The built-in script accessors are gone (replaced by placeholders)."""
    for name in ("_zero_flag_proof", "_overflow_sum_proof", "_overflow_diff_proof"):
        assert not hasattr(KoikaProver, name), (
            f"KoikaProver.{name} should be removed; the built-in scripts are "
            "placeholder theorems now."
        )


def test_generated_module_uses_modern_notations():
    """The lowered module must not reference the unimportable bare `Div0.*`
    (only the canonical `Nat.Div0.*`, which is in scope via PeanoNat)."""
    import re
    out = convert(_alu_style_module())
    text = out.coq_source if hasattr(out, "coq_source") else str(out)
    assert re.search(r"(?<!Nat\.)Div0\.", text) is None, "bare Div0.* reference"
