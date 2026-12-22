# tests/unit/test_refinement_miter.py
# 
# Generic refinement miter: formal state-equality proof (k-induction).

import shutil
import pytest
from pathlib import Path


from isir.verification.model_checker import _ric3_binary as _find_ric3

pytestmark = [
    pytest.mark.skipif(shutil.which("sby") is None, reason="sby not available"),
    pytest.mark.skipif(_find_ric3() is None, reason="ric3 not available"),
]


def _counter_spec():
    from isir.parser.parser import parse_isir
    from isir.lowering.ast_to_isir import convert_ast_to_isir_module
    return convert_ast_to_isir_module(
        parse_isir(Path("examples/counter/counter.isir")).module)


def test_refinement_miter_proves_identical_candidate(tmp_path):
    from isir.lowering.isir_to_rtl_direct import emit as direct_emit
    from isir.verification.refinement_miter import prove_refinement

    spec = _counter_spec()
    rtl, _ = direct_emit(spec, tmp_path, policy="sim")
    res = prove_refinement(spec, rtl, tmp_path / "miter", engine="induction")
    assert res.status == "proved", res.message
    assert "count" in res.compared


def test_refinement_miter_disproves_divergent_candidate(tmp_path):
    from isir.lowering.isir_to_rtl_direct import emit as direct_emit
    from isir.verification.refinement_miter import prove_refinement

    spec = _counter_spec()
    rtl, _ = direct_emit(spec, tmp_path, policy="sim")
    bad = tmp_path / "counter_bad.v"
    bad.write_text(Path(rtl).read_text().replace("(count + 1)", "(count + 2)"))
    res = prove_refinement(spec, bad, tmp_path / "miter", engine="induction")
    assert res.status == "disproved", res.message


def test_refinement_miter_result_dict_and_cli_flag():
    from isir.verification.refinement_miter import RefinementMiterResult
    from isir.cli.verify import _setup_arg_parser

    assert RefinementMiterResult().to_dict()["capability"] == "refinement_contract"
    args = _setup_arg_parser().parse_args(
        ["x.isir", "--candidate-rtl", "c.v", "--refinement-miter"])
    assert args.refinement_miter is True


def _out_spec():
    from isir.dialects import isir
    mod = isir.SpecModule(name="outtest")
    mod.clocks = [{"name": "clk", "edge": "posedge"}]
    mod.resets = [{"name": "rst", "polarity": "active_high", "async": False,
                   "affects": "all"}]
    mod.state_ops = [isir.SpecStateOp(state_name="x", kind="register",
                                      data_type="bits<4>", initial=0)]
    mod.outputs = [isir.Interface(name="y", direction="output", data_type="bits<4>")]
    mod.rule_ops = [isir.SpecRuleOp(rule_name="r", condition="true",
                                    actions=["(write x (add (read x) 1))",
                                             "(write y (read x))"])]
    return mod


def test_refinement_miter_compares_driven_outputs(tmp_path):
    from isir.lowering.isir_to_rtl_direct import emit as direct_emit
    from isir.verification.refinement_miter import prove_refinement

    spec = _out_spec()
    rtl, _ = direct_emit(spec, tmp_path, policy="sim")
    res = prove_refinement(spec, rtl, tmp_path / "miter", engine="induction", depth=20)
    assert res.status == "proved", res.message
    assert "y" in res.compared


def test_refinement_miter_candidate_state_name_map(tmp_path):
    import re
    from isir.lowering.isir_to_rtl_direct import emit as direct_emit
    from isir.verification.refinement_miter import prove_refinement

    spec = _out_spec()
    rtl, _ = direct_emit(spec, tmp_path, policy="sim")
    bad = tmp_path / "renamed.v"
    bad.write_text(re.sub(r"\bx\b", "x_q", Path(rtl).read_text()))
    r1 = prove_refinement(spec, bad, tmp_path / "m1", engine="induction", depth=20)
    r2 = prove_refinement(spec, bad, tmp_path / "m2", engine="induction", depth=20,
                          candidate_state_names={"x": "x_q"})
    assert r1.status == "disproved"
    assert r2.status == "proved", r2.message


def _mem_spec():
    from isir.dialects import isir
    mod = isir.SpecModule(name="mmit")
    mod.clocks = [{"name": "clk", "edge": "posedge"}]
    mod.resets = [{"name": "rst", "polarity": "active_high", "async": False,
                   "affects": "all"}]
    mod.inputs = [isir.Interface(name="din", direction="input", data_type="bits<8>")]
    mod.state_ops = [
        isir.SpecStateOp(state_name="ptr", kind="register", data_type="bits<2>",
                         initial=0),
        isir.SpecStateOp(state_name="m", kind="memory",
                         data_type="memory(bits<8>, 4)"),
    ]
    mod.rule_ops = [isir.SpecRuleOp(rule_name="wr", condition="true",
                                    actions=["(write ptr (add (read ptr) 1))",
                                             "(mem_write m (read ptr) (read din))"])]
    return mod


def test_refinement_miter_observes_memory(tmp_path):
    from isir.lowering.isir_to_rtl_direct import emit as direct_emit
    from isir.verification.refinement_miter import prove_refinement

    spec = _mem_spec()
    rtl, _ = direct_emit(spec, tmp_path, policy="sim")
    res = prove_refinement(spec, rtl, tmp_path / "miter")
    assert res.status == "proved", res.message
    assert res.memory_observation == "observed"
    assert "m" in res.compared


def test_refinement_miter_disproves_memory_divergence(tmp_path):
    from isir.lowering.isir_to_rtl_direct import emit as direct_emit
    from isir.verification.refinement_miter import prove_refinement

    spec = _mem_spec()
    rtl, _ = direct_emit(spec, tmp_path, policy="sim")
    bad = tmp_path / "bad.v"
    bad.write_text(Path(rtl).read_text().replace("m[ptr] <= din;",
                                                 "m[ptr] <= (din + 1);"))
    res = prove_refinement(spec, bad, tmp_path / "miter")
    assert res.status == "disproved", res.message
    assert res.memory_observation == "observed"
