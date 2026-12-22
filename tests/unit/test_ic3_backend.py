# tests/unit/test_ic3_backend.py
# IC3 backend selection: abc_pdr (sby) vs rIC3 (AIGER).

from isir.verification.model_checker import (
    IC3_BACKENDS, resolve_ic3_backend, _parse_ric3_result,
    run_ic3_model_check,
)


def test_ic3_backends_declared():
    assert IC3_BACKENDS == ("abc_pdr", "ric3")


def test_resolve_ic3_backend_default_and_config(monkeypatch):
    monkeypatch.delenv("INTERSCOPE_IC3_BACKEND", raising=False)
    assert resolve_ic3_backend({}) == "ric3"
    assert resolve_ic3_backend({"verification": {"ic3_backend": "abc_pdr"}}) == "abc_pdr"
    assert resolve_ic3_backend({"verification": {"ic3_backend": "bogus"}}) == "ric3"


def test_resolve_ic3_backend_env_wins(monkeypatch):
    monkeypatch.setenv("INTERSCOPE_IC3_BACKEND", "ric3")
    assert resolve_ic3_backend({"verification": {"ic3_backend": "abc_pdr"}}) == "ric3"


def test_parse_ric3_result_lines():
    assert _parse_ric3_result("noise\nP0: UNSAT\nstat\n") == "proved"
    assert _parse_ric3_result("P0: SAT(3)\n") == "disproved"
    assert _parse_ric3_result("P0: UNKNOWN(5)\n") == "inconclusive"
    assert _parse_ric3_result("") == "inconclusive"


def test_run_ic3_unknown_backend_is_error():
    r = run_ic3_model_check("x.v", "top", backend="bogus")
    assert r["status"] == "error" and r["success"] is False


def test_write_ic3_aiger_from_tiny_rtl(tmp_path):
    import shutil
    import pytest
    if not shutil.which("yosys"):
        pytest.skip("yosys not installed")
    from isir.verification.model_checker import _write_ic3_aiger
    v = tmp_path / "t.v"
    v.write_text(
        "module t(input logic clk, input logic rst);\n"
        "  logic [3:0] c = 0;\n"
        "  always_ff @(posedge clk) if (rst) c <= 0; else c <= c + 1;\n"
        "  always @(posedge clk) assert (c < 16);\n"
        "endmodule\n")
    aig = tmp_path / "t.aig"
    err = _write_ic3_aiger(v, "t", aig, timeout=120)
    assert err is None and aig.exists()
    assert aig.read_text(errors="ignore").startswith("aig ")


# --- unified mc_prover selection ---

def test_mc_provers_declared():
    from isir.verification.model_checker import MC_PROVERS, resolve_mc_prover
    assert MC_PROVERS == ("bmc", "induction", "abc_pdr", "ric3", "houdini")
    monkeypatch = None  # placeholder to satisfy lint; use explicit below


def test_resolve_mc_prover_default_and_config(monkeypatch):
    from isir.verification.model_checker import resolve_mc_prover
    monkeypatch.delenv("INTERSCOPE_MC_PROVER", raising=False)
    assert resolve_mc_prover({}) == "ric3"
    assert resolve_mc_prover({"verification": {"mc_prover": "abc_pdr"}}) == "abc_pdr"
    assert resolve_mc_prover({"verification": {"mc_prover": "houdini"}}) == "houdini"
    assert resolve_mc_prover({"verification": {"mc_prover": "bogus"}}) == "ric3"


def test_resolve_mc_prover_env_wins(monkeypatch):
    from isir.verification.model_checker import resolve_mc_prover
    monkeypatch.setenv("INTERSCOPE_MC_PROVER", "abc_pdr")
    assert resolve_mc_prover({"verification": {"mc_prover": "ric3"}}) == "abc_pdr"


def test_resolve_mc_prover_deprecated_ic3_backend_fallback():
    from isir.verification.model_checker import resolve_mc_prover
    # old key still honored as a fallback
    assert resolve_mc_prover({"verification": {"ic3_backend": "abc_pdr"}}) == "abc_pdr"
