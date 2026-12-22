# tests/sat_gate/test_houdini_candidate_producer.py

from isir.parser.parser import parse_isir
from isir.lowering.ast_to_isir import convert_ast_to_isir_module


def _spec():
    return convert_ast_to_isir_module(parse_isir("examples/bpu/bpu.isir").module)


def test_reachable_cti_is_cex_found_not_forward():
    # bpu.predict_equals_taken_threshold is non-inductive with a REACHABLE CTI
    # (a genuine counterexample), so the CTI probe resolves it to CEX_FOUND and
    # does NOT offer a strengthening candidate.
    from isir.verification.proof.proof_skill import LLMProofSkill
    cfg = {"sat_gating_enabled": True,
           "sat_gating": {"houdini": {"assembler": {"enabled": True}}}}
    sk = LLMProofSkill(config=cfg)
    d = sk._try_sat_gate(_spec(), "predict_equals_taken_threshold")
    assert getattr(d.action, "value", None) == "cex_found"
    assert len(sk._get_hint_router().pool.active_hints()) == 0


def test_reachable_cti_offers_no_candidate_without_assembler():
    from isir.verification.proof.proof_skill import LLMProofSkill
    cfg = {"sat_gating_enabled": True}
    sk = LLMProofSkill(config=cfg)
    d = sk._try_sat_gate(_spec(), "predict_equals_taken_threshold")
    assert getattr(d.action, "value", None) == "cex_found"
    assert len(sk._get_hint_router().pool.active_hints()) == 0
