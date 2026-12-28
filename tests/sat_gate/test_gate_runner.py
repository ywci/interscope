# tests/sat_gate/test_gate_runner.py

from isir.parser.parser import parse_isir
from isir.lowering.ast_to_isir import convert_ast_to_isir_module
from isir.verification.sat_gate.gate_runner import run_gate
from isir.verification.sat_gate.policy import EvidenceAction


def _load(name):
    return convert_ast_to_isir_module(
        parse_isir(f"examples/{name}/{name}.isir").module
)


def test_saturating_counter_inductive_pair():
    results, metrics = run_gate(_load("saturating_counter"))
    cr = [r for r in results if r.property == "count_in_range"]
    assert len(cr) == 1
    assert cr[0].base_status == "unsat"
    assert cr[0].step_status == "unsat"
    assert cr[0].evidence_action is EvidenceAction.PROVE_STEP
    assert metrics.coverage() == 1.0
    assert metrics.firing_rate() == 1.0


def test_counter_inductive_pair():
    results, _ = run_gate(_load("counter"))
    cb = [r for r in results if r.property == "counter_bound"]
    assert len(cb) == 1
    assert cb[0].evidence_action is EvidenceAction.PROVE_STEP


def test_fifo_memory_inductive_pair():
    results, _ = run_gate(_load("fifo"))
    cb = [r for r in results if r.property == "count_bound"]
    assert len(cb) == 1
    assert cb[0].base_status == "unsat"
    assert cb[0].step_status == "unsat"
    assert cb[0].evidence_action is EvidenceAction.PROVE_STEP
    assert cb[0].certified is True


def test_t3_certificate_required_for_prove_step(monkeypatch):
    import isir.verification.sat_gate.gate_runner as gr
    monkeypatch.setattr(gr, "_t3_certified", lambda cnf, *a, **k: False)
    # force a cold certification cache so the mock is exercised, not a stale hit
    monkeypatch.setattr(gr.sat_cache_store, "load_cert", lambda key: None)
    monkeypatch.setattr(gr.sat_cache_store, "save_cert", lambda key, c: None)
    rows, _ = gr.run_gate(_load("counter"))
    cb = [r for r in rows if r.property == "counter_bound"][0]
    assert cb.evidence_action is EvidenceAction.FORWARD
    assert cb.certified is False


def test_dual_encoder_required_for_prove_step(monkeypatch):
    import isir.verification.sat_gate.gate_runner as gr
    monkeypatch.setattr(gr, "_dual_encoder_agrees", lambda *a, **k: False)
    monkeypatch.setattr(gr.sat_cache_store, "load_cert", lambda key: None)
    monkeypatch.setattr(gr.sat_cache_store, "save_cert", lambda key, c: None)
    rows, _ = gr.run_gate(_load("counter"))
    cb = [r for r in rows if r.property == "counter_bound"][0]
    assert cb.evidence_action is EvidenceAction.FORWARD
    assert cb.certified is False


def test_t3_certificate_marked_for_cnf_inductive_pair():
    rows, _ = run_gate(_load("counter"))
    cb = [r for r in rows if r.property == "counter_bound"][0]
    assert cb.certified is True


def test_memory_base_entail_required(monkeypatch):
    import isir.verification.mc_smt as mc
    import isir.verification.sat_gate.gate_runner as gr
    monkeypatch.setattr(mc, "_base_entail_memory", lambda *a, **k: "sat")
    # force a cold result cache so the mock is exercised, not a stale hit
    monkeypatch.setattr(gr.sat_cache_store, "load_result", lambda prefix, key: None)
    monkeypatch.setattr(gr.sat_cache_store, "save_result", lambda prefix, key, status: None)
    monkeypatch.setattr(gr.sat_cache_store, "load_cert", lambda key: None)
    monkeypatch.setattr(gr.sat_cache_store, "save_cert", lambda key, c: None)
    rows, _ = run_gate(_load("fifo"))
    cb = [r for r in rows if r.property == "count_bound"][0]
    assert cb.base_status == "sat"
    assert cb.evidence_action is EvidenceAction.FORWARD


def test_gate_config_disables_gate():
    from isir.verification.sat_gate.gate_config import GateConfig
    rows, _ = run_gate(_load("counter"), config=GateConfig(kill_switch=True))
    assert rows == []
    rows, _ = run_gate(_load("counter"), config=GateConfig(sat_gating_enabled=False))
    assert rows == []


def test_houdini_hook_upgrades_forward_row_when_certified():
    from isir.dialects import isir
    from isir.verification.sat_gate.gate_runner import GateResult, apply_houdini_to_rows

    mod = isir.SpecModule(name="hookspec")
    mod.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="tick", condition="true",
                                        actions=["(write x (add (read x) 1))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="p_bound", kind="safety",
        expression={"kind": "always", "operand": "(le (read x) 15)"}))
    row = GateResult(property="p_bound", base_status="unknown",
                     step_status="sat", evidence_action=EvidenceAction.FORWARD)
    changed = apply_houdini_to_rows([row], mod, ["(le (read x) 15)"])
    assert changed == 1
    assert row.evidence_action is EvidenceAction.PROVE_STEP and row.certified is True


def test_houdini_hook_does_nothing_without_entailment():
    from isir.dialects import isir
    from isir.verification.sat_gate.gate_runner import GateResult, apply_houdini_to_rows

    mod = isir.SpecModule(name="hookspec2")
    mod.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="tick", condition="true",
                                        actions=["(write x (add (read x) 1))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="p_low", kind="safety",
        expression={"kind": "always", "operand": "(le (read x) 7)"}))
    row = GateResult(property="p_low", base_status="unknown",
                     step_status="sat", evidence_action=EvidenceAction.FORWARD)
    assert apply_houdini_to_rows([row], mod, ["(le (read x) 15)"]) == 0
    assert row.evidence_action is EvidenceAction.FORWARD


def test_uninterpreted_function_design_gets_verdict():
    # blackbox uses an uninterpreted `sigmoid` in a transition; the SMT
    # fallback must declare it (QF_UF) rather than reject as unsupported.
    results, _ = run_gate(_load("blackbox"))
    row = [r for r in results if r.property == "y_bounded"]
    assert len(row) == 1
    assert not (row[0].base_status == "unknown" and row[0].step_status == "unknown")


def test_clamp_builtin_design_gets_verdict():
    # softmax inlines `min` to `clamp`, which the SMT route handles.
    results, _ = run_gate(_load("softmax_engine"))
    row = [r for r in results if r.property == "out_equals_x_minus_row_max"]
    assert len(row) == 1
    assert not (row[0].base_status == "unknown" and row[0].step_status == "unknown")


def test_apply_houdini_runs_assembler_once(monkeypatch):
    # classic_largest is target-independent: multiple FORWARD rows must share
    # one run_houdini call (not one per row).
    from isir.verification.sat_gate import houdini_assembler as ha
    from isir.verification.sat_gate.policy import EvidenceAction
    from isir.verification.sat_gate.gate_runner import apply_houdini_to_rows

    m = _load("counter_pair")
    rows, _ = run_gate(m)
    for r in rows:
        r.evidence_action = EvidenceAction.FORWARD
    from isir.verification.sat_gate.isir_bridge import always_operand
    cands = [always_operand(m, p.prop_name)
             for p in getattr(m, "property_ops", [])
             if always_operand(m, p.prop_name)]
    calls = {"n": 0}
    real = ha.run_houdini

    def counting(*a, **k):
        calls["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(ha, "run_houdini", counting)
    apply_houdini_to_rows(rows, m, cands)
    assert calls["n"] <= 1


def test_non_inductive_reachable_cti_is_report_cex():
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    from isir.verification.sat_gate.gate_runner import run_gate
    from isir.verification.sat_gate.policy import EvidenceAction
    m = convert_ast_to_isir_module(parse_isir("examples/bpu/bpu.isir").module)
    rows, _ = run_gate(m)
    by_prop = {r.property: r for r in rows}
    r = by_prop.get("predict_equals_taken_threshold")
    assert r is not None
    assert r.step_status == "sat" and r.base_status == "unsat"
    assert r.evidence_action is EvidenceAction.REPORT_CEX


def test_cti_probe_disabled_keeps_forward():
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    from isir.verification.sat_gate.gate_runner import run_gate
    from isir.verification.sat_gate.gate_config import GateConfig
    from isir.verification.sat_gate.policy import EvidenceAction
    m = convert_ast_to_isir_module(parse_isir("examples/bpu/bpu.isir").module)
    cfg = GateConfig(cti_probe_enabled=False)
    rows, _ = run_gate(m, config=cfg)
    by_prop = {r.property: r for r in rows}
    r = by_prop.get("predict_equals_taken_threshold")
    assert r is not None
    assert r.step_status == "sat" and r.base_status == "unsat"
    assert r.evidence_action is EvidenceAction.FORWARD


def test_cex_probe_master_disabled_keeps_forward():
    # cex_probe_enabled=False is the master switch: even though cti_probe is on,
    # a reachable CTI must fall back to FORWARD (no REPORT_CEX pruning).
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    from isir.verification.sat_gate.gate_runner import run_gate
    from isir.verification.sat_gate.gate_config import GateConfig
    from isir.verification.sat_gate.policy import EvidenceAction
    m = convert_ast_to_isir_module(parse_isir("examples/bpu/bpu.isir").module)
    cfg = GateConfig(cex_probe_enabled=False, cti_probe_enabled=True)
    rows, _ = run_gate(m, config=cfg)
    by_prop = {r.property: r for r in rows}
    r = by_prop.get("predict_equals_taken_threshold")
    assert r is not None
    assert r.step_status == "sat" and r.base_status == "unsat"
    assert r.evidence_action is EvidenceAction.FORWARD


def test_cex_source_breakdown_counts_cti():
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    from isir.verification.sat_gate.gate_runner import run_gate
    m = convert_ast_to_isir_module(parse_isir("examples/bpu/bpu.isir").module)
    rows, metrics = run_gate(m)
    # predict_equals_taken_threshold is non-inductive with a reachable CTI, so
    # it is a reachable-CTI (not base-entail) counterexample.
    assert metrics.cex_cti_count >= 1
    assert metrics.cex_base_count == 0


def test_gate_metrics_resolution_rate():
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    from isir.verification.sat_gate.gate_runner import run_gate
    m = convert_ast_to_isir_module(parse_isir("examples/bpu/bpu.isir").module)
    rows, metrics = run_gate(m)
    # bpu has 2 always obligations: 1 prove_step + 1 report_cex -> 100% handled.
    assert metrics.eligible_pre == 2
    assert metrics.handled_count() == 2
    assert metrics.resolution_rate() == 1.0
    assert metrics.cex_base_count == 0
    assert metrics.cex_cti_count == 1


def test_t3_certification_is_cached_and_reused():
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    from isir.verification.sat_gate.gate_runner import run_gate
    m = convert_ast_to_isir_module(parse_isir("examples/counter/counter.isir").module)
    rows1, _ = run_gate(m)
    rows2, metrics2 = run_gate(m)
    # a second run on the same design reuses the checked T3 certificate, and
    # the reused verdicts agree with the freshly-certified ones.
    assert metrics2.cert_reuse_count >= 1
    assert [r.certified for r in rows1] == [r.certified for r in rows2]


def test_cti_probe_is_cached_and_reused():
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    from isir.verification.sat_gate.gate_runner import run_gate
    m = convert_ast_to_isir_module(parse_isir("examples/bpu/bpu.isir").module)
    rows1, _ = run_gate(m)
    rows2, metrics2 = run_gate(m)
    assert metrics2.cti_reuse_count >= 1
    a1 = [r.evidence_action.value if r.evidence_action else None for r in rows1]
    a2 = [r.evidence_action.value if r.evidence_action else None for r in rows2]
    assert a1 == a2


def test_smt_and_membase_results_are_cached_and_reused():
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    from isir.verification.sat_gate.gate_runner import run_gate
    # alu exercises the SMT fallback (mul/div); fifo exercises the memory base.
    for design in ("alu", "fifo"):
        m = convert_ast_to_isir_module(parse_isir(f"examples/{design}/{design}.isir").module)
        rows1, _ = run_gate(m)
        rows2, metrics2 = run_gate(m)
        assert metrics2.smt_reuse_count + metrics2.membase_reuse_count >= 1
        key = lambda r: (r.base_status, r.step_status,
                         r.evidence_action.value if r.evidence_action else None)
        assert [key(r) for r in rows1] == [key(r) for r in rows2]


def test_houdini_wide_atom_pool_fallback(monkeypatch):
    from isir.dialects import isir
    from isir.verification.sat_gate import houdini_assembler as ha
    from isir.verification.sat_gate.gate_runner import (
        GateResult, apply_houdini_to_rows,
    )

    mod = isir.SpecModule(name="hookspec_wide")
    mod.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="tick", condition="true",
                                        actions=["(write x (add (read x) 1))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="p_low", kind="safety",
        expression={"kind": "always", "operand": "(le (read x) 7)"}))
    row = GateResult(property="p_low", base_status="unknown",
                     step_status="sat", evidence_action=EvidenceAction.FORWARD)

    pools = []
    real = ha.run_houdini

    def cap(pool, *a, **k):
        pools.append(list(pool))
        return real(pool, *a, **k)

    monkeypatch.setattr(ha, "run_houdini", cap)
    # this false target is normally caught by the bounded-cex prefilter; stub
    # the prefilter out so the wide-pool fallback path is exercised
    import importlib
    bf = importlib.import_module("isir.verification.sat_gate.bounded_fallback")
    monkeypatch.setattr(bf, "bounded_fallback", lambda *a, **k: "safe")
    from isir.verification.sat_gate.gate_config import GateConfig
    cfg = GateConfig(houdini_mode="property_directed")
    assert apply_houdini_to_rows([row], mod, [], config=cfg) == 0
    # the wide pool (target + template atoms) must have been tried after the narrow one
    assert any(len(p) > 1 for p in pools)


def test_houdini_ic3_mined_fallback_pool(monkeypatch, tmp_path):
    from isir.dialects import isir
    from isir.verification.sat_gate import houdini_assembler as ha
    from isir.verification.sat_gate import aig_backend as ab
    from isir.verification.sat_gate import sat_cache_store
    from isir.verification.sat_gate.gate_runner import (
        GateResult, apply_houdini_to_rows,
    )

    monkeypatch.setattr(sat_cache_store, "_CACHE_DIR", tmp_path / "cache")

    mod = isir.SpecModule(name="hookspec_mined")
    mod.state_ops.append(isir.SpecStateOp(state_name="x", kind="register",
                                          data_type="bits<4>", initial=0))
    mod.rule_ops.append(isir.SpecRuleOp(rule_name="tick", condition="true",
                                        actions=["(write x (add (read x) 1))"]))
    mod.property_ops.append(isir.SpecPropertyOp(
        prop_name="p_low", kind="safety",
        expression={"kind": "always", "operand": "(le (read x) 7)"}))
    row = GateResult(property="p_low", base_status="unknown",
                     step_status="sat", evidence_action=EvidenceAction.FORWARD)

    mined = []
    monkeypatch.setattr(ab, "mine_isir_invariants",
                        lambda *a, **k: mined.append(1) or ["(le (read x) 2)"])
    import importlib
    bf = importlib.import_module("isir.verification.sat_gate.bounded_fallback")
    monkeypatch.setattr(bf, "bounded_fallback", lambda *a, **k: "safe")
    pools = []
    real = ha.run_houdini

    def cap(pool, *a, **k):
        pools.append(list(pool))
        return real(pool, *a, **k)

    monkeypatch.setattr(ha, "run_houdini", cap)
    from isir.verification.sat_gate.gate_config import GateConfig
    cfg = GateConfig(houdini_mode="property_directed")
    assert apply_houdini_to_rows([row], mod, [], config=cfg) == 0
    assert mined, "mine_isir_invariants should have been called"
    assert any("(le (read x) 2)" in p for p in pools)
