# tests/sat_gate/test_houdini_metrics.py

from isir.verification.sat_gate.houdini_assembler import (
    HoudiniMetrics, HoudiniResult, HoudiniRemoval,
)


def test_houdini_metrics_record_and_dict():
    r = HoudiniResult(surviving=["p"], removed=[HoudiniRemoval("q", "initiation", 1)],
                      rounds=2, solver_calls=5, inductive=True)
    m = HoudiniMetrics()
    m.record_run(r, 0.5)
    m.record_entailment(True)
    m.record_entailment(False)
    m.record_certified(True)
    m.record_fallback("budget")
    d = m.to_dict()
    assert d["runs"] == 1 and d["candidate_count"] == 2 and d["survivors"] == 1
    assert d["rounds"] == 2 and d["solver_calls"] == 5
    assert d["entailment_pass"] == 1 and d["entailment_fail"] == 1
    assert d["fallback_reasons"] == {"budget": 1}
    assert d["added_seconds"] == 0.5 and d["certified"] == 1


def test_gate_hook_records_houdini_metrics():
    from isir.dialects import isir
    from isir.verification.sat_gate.gate_runner import GateResult, apply_houdini_to_rows
    from isir.verification.sat_gate.gate_config import GateConfig
    from isir.verification.sat_gate.policy import EvidenceAction

    mod = isir.SpecModule(name="hm")
    mod.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="tick", condition="true",
                                        actions=["(write x (add (read x) 1))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="p_bound", kind="safety",
        expression={"kind": "always", "operand": "(le (read x) 15)"}))
    row = GateResult(property="p_bound", base_status="unknown",
                     step_status="sat", evidence_action=EvidenceAction.FORWARD)
    m = HoudiniMetrics()
    changed = apply_houdini_to_rows([row], mod, ["(le (read x) 15)"],
                                    config=GateConfig(), metrics=m)
    assert changed == 1
    assert m.runs == 1 and m.survivors == 1
    assert m.entailment_pass == 1 and m.certified == 1
