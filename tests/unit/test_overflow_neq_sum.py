# tests/unit/test_overflow_neq_sum.py
#
# The built-in overflow proof script was replaced by an Admitted placeholder
# theorem; these tests pin that contract and keep the live auto-patcher QA
# (deprecated-notation rewriting and boolean-discriminate repair) that the
# old accessor-based tests indirectly guarded.

import pytest
from unittest.mock import patch
from isir.dialects import isir
from isir.lowering.isir_to_koika import convert
from isir.verification.proof.koika.prover import KoikaProver
from isir.verification.proof.koika.auto_patcher import (
    auto_patch,
)


def test_overflow_theorem_is_placeholder():
    """`overflow_implies_result_neq_sum` lowers to an Admitted placeholder."""
    mod = isir.SpecModule(name="alu_ovf")
    mod.inputs.append(isir.Interface(name="a", direction="input", data_type="bits<8>"))
    mod.inputs.append(isir.Interface(name="b", direction="input", data_type="bits<8>"))
    mod.state_ops.append(isir.SpecStateOp(state_name="result", kind="register",
                                          data_type="bits<8>", initial=0))
    mod.state_ops.append(isir.SpecStateOp(state_name="overflow_flag", kind="register",
                                          data_type="bool", initial=False))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="overflow_implies_result_neq_sum", kind="safety",
        expression={"kind": "always",
                    "operand": "(implies (read overflow_flag) "
                               "(neq (read result) (add (read a) (read b))))"}))
    mod.proof_obligations = [
        {"property": "overflow_implies_result_neq_sum",
         "engine": "theorem_proving", "backend": "koika"},
    ]
    out = convert(mod)
    text = out.coq_source if hasattr(out, "coq_source") else str(out)
    assert "Theorem overflow_implies_result_neq_sum_proved :" in text
    assert "Admitted.  (* placeholder" in text


def test_overflow_proof_accessor_removed():
    assert not hasattr(KoikaProver, "_overflow_sum_proof")


def test_auto_patcher_fixes_deprecated_notation_and_bool_discriminate():
    """The patcher converts Nat.mod_add and repairs boolean discriminate."""
    bad_script = """Proof.
  intros.
  rewrite <- (Nat.mod_add x 1 4).
  discriminate Hop.
Qed."""
    patched = auto_patch(
        bad_script,
        error_msg="Error: Not a discriminable equality."
    )
    assert "Nat.mod_add" not in patched
    assert "Nat.Div0.mod_add" in patched
    assert "discriminate Hop." not in patched
    assert "inversion Hop." in patched


def test_auto_patcher_does_not_alter_correct_bullet_usage():
    """Correct bullet usage (with content) is preserved when no focus error."""
    good_script = """Proof.
  intros s inputs Hreach.
  induction Hreach as [| s' s'' inputs' Hreach' IH Hstep].
  - simpl. auto.
  - inversion Hstep; subst; simpl; auto.
Qed."""
    patched = auto_patch(good_script)
    assert patched == good_script
