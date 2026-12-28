# tests/sat_gate/test_live_gate.py

from isir.parser.parser import parse_isir
from isir.lowering.ast_to_isir import convert_ast_to_isir_module
from isir.verification.sat_gate.live_gate import (
    LiveGate, ObligationAction, Whitelist,
)
from isir.verification.sat_gate.gate_config import GateConfig


def _spec():
    return convert_ast_to_isir_module(
        parse_isir("examples/counter/counter.isir").module
    )


def test_kill_switch_forces_forward():
    cfg = GateConfig(kill_switch=True)
    gate = LiveGate(config=cfg)
    d = gate.gate_obligation(_spec(), "counter_bound")
    assert d.action is ObligationAction.FORWARD


def test_inductive_property_is_sat_gated():
    gate = LiveGate()
    d = gate.gate_obligation(_spec(), "counter_bound")
    assert d.action is ObligationAction.SAT_GATED


def test_unknown_property_forwards():
    gate = LiveGate()
    d = gate.gate_obligation(_spec(), "no_such_property")
    assert d.action is ObligationAction.FORWARD


def test_whitelist_escalation_skips_gate():
    wl = Whitelist(max_failures_before_escalation=2)
    gate = LiveGate(whitelist=wl)
    # two downstream failures -> the escalation.
    assert wl.record_downstream_failure("counter_bound") is False
    assert wl.record_downstream_failure("counter_bound") is True
    d = gate.gate_obligation(_spec(), "counter_bound")
    assert d.action is ObligationAction.FORWARD
    assert d.reason == "whitelist-escalated"


def test_gate_obligation_accepts_houdini_candidates():
    gate = LiveGate(config=GateConfig(houdini_assembler_enabled=True))
    d = gate.gate_obligation(_spec(), "counter_bound",
                             houdini_candidates=["(le (read count) 15)"])
    assert d.action is ObligationAction.SAT_GATED


def test_base_sat_disposes_to_report_cex():
    from isir.verification.sat_gate.gate_runner import _disposition
    from isir.verification.sat_gate.policy import EvidenceAction
    assert _disposition("sat", "unsat") is EvidenceAction.REPORT_CEX


def test_report_cex_routes_to_cex_found():
    from isir.verification.sat_gate.gate_runner import GateResult
    from isir.verification.sat_gate.policy import EvidenceAction
    gate = LiveGate()
    gr = GateResult(property="p", base_status="sat", step_status="unsat",
                    evidence_action=EvidenceAction.REPORT_CEX)
    d = gate._route(gr, "p")
    assert d.action is ObligationAction.CEX_FOUND


def test_live_gate_caches_rows_across_obligations(monkeypatch):
    import isir.verification.sat_gate.gate_runner as gr

    calls = []
    real = gr.run_gate

    def cap(*a, **k):
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(gr, "run_gate", cap)
    gate = LiveGate()
    spec = _spec()
    d1 = gate.gate_obligation(spec, "counter_bound")
    d2 = gate.gate_obligation(spec, "counter_bound")
    assert d1.action is ObligationAction.SAT_GATED
    assert d2.action is ObligationAction.SAT_GATED
    assert len(calls) == 1
