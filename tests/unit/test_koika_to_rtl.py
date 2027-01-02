# tests/unit/test_koika_to_rtl.py
#
# Unit tests for the ISIR → Kōika RTL synthesis pass (Coq-DSL version).
# Covers Coq file generation, parameter resolution, and mocked compilation.

import subprocess
import pytest
from pathlib import Path
from unittest.mock import patch, MagicMock
from isir.dialects import isir, rtl
from isir.lowering import koika_to_rtl
from isir.lowering.koika_to_rtl import (
    convert,
    _generate_coq_design,
    _resolve_type,
    _safe_width,
    _capitalize,
    KoikaToRTLError,
)


def _make_spec_module(name="test", params=None):
    """Return a fresh SpecModule with optional parameters (dict)."""
    mod = isir.SpecModule(name=name)
    if params is not None:
        mod.parameters = params
    return mod


class TestParameterResolution:
    def test_simple_substitution(self):
        assert _resolve_type("bits<DATA_WIDTH>", {"DATA_WIDTH": 16}) == "bits<16>"
        assert _resolve_type("bits<W>", {"W": 8}) == "bits<8>"
        assert _resolve_type("bool", {}) == "bool"

    def test_no_substitution_needed(self):
        assert _resolve_type("bits<32>", {"DATA_WIDTH": 16}) == "bits<32>"

    def test_multiple_params(self):
        assert _resolve_type("bits<W>", {"W": 12, "H": 8}) == "bits<12>"


class TestSafeWidth:
    def test_concrete_types(self):
        assert _safe_width("bool") == 1
        assert _safe_width("bits<8>") == 8
        assert _safe_width("bits<32>") == 32

    def test_fallback(self):
        assert _safe_width("bits<W>") == 32
        assert _safe_width("unknown") == 32


class TestCoqGeneration:
    def test_minimal_design(self):
        mod = _make_spec_module("minimal")
        mod.state_ops.append(
            isir.SpecStateOp(state_name="cnt", kind="register", data_type="bits<8>", initial=0)
)
        mod.rule_ops.append(
            isir.SpecRuleOp(
                rule_name="inc",
                condition="true",
                actions=["(write cnt (add (read cnt) 1))"]
)
)
        coq = _generate_coq_design(mod, {})
        assert "Require Import Koika.Frontend." in coq
        assert "Inductive reg_t :=" in coq
        assert "Cnt" in coq
        assert "Inductive rule_name_t :=" in coq
        assert "Step_merged" in coq
        assert "bits_t 8" in coq
        assert "read0(Reg_Cnt)" in coq
        assert "write0(Reg_Cnt" in coq
        assert "|>" in coq
        assert "Extraction" in coq

    def test_conditional_rule(self):
        mod = _make_spec_module("cond")
        mod.state_ops.append(
            isir.SpecStateOp(state_name="flag", kind="register", data_type="bool", initial=False)
)
        mod.rule_ops.append(
            isir.SpecRuleOp(
                rule_name="toggle",
                condition="(not (read flag))",
                actions=["(write flag true)"]
)
)
        coq = _generate_coq_design(mod, {})
        assert "if" in coq
        assert "then" in coq
        assert "else" in coq
        assert "write0(Reg_Flag" in coq

    def test_arithmetic_expression(self):
        mod = _make_spec_module("arith")
        mod.state_ops.append(
            isir.SpecStateOp(state_name="x", kind="register", data_type="bits<32>", initial=0)
)
        mod.rule_ops.append(
            isir.SpecRuleOp(
                rule_name="compute",
                condition="true",
                actions=["(write x (add (mul (read x) 3) 1))"]
)
)
        coq = _generate_coq_design(mod, {})
        assert "Inductive reg_t" in coq
        assert "Extraction" in coq
        assert "Compute_act_0" not in coq

    def test_sequential_scheduler(self):
        mod = _make_spec_module("seq")
        mod.state_ops.append(
            isir.SpecStateOp(state_name="a", kind="register", data_type="bits<8>", initial=0)
)
        mod.rule_ops.append(
            isir.SpecRuleOp(rule_name="step1", condition="true", actions=["(write a 1)"])
)
        mod.rule_ops.append(
            isir.SpecRuleOp(rule_name="step2", condition="true", actions=["(write a 2)"])
)
        coq = _generate_coq_design(mod, {})
        assert "Step_merged |> done" in coq

    def test_initial_values(self):
        mod = _make_spec_module("init")
        mod.state_ops.append(
            isir.SpecStateOp(state_name="ready", kind="register", data_type="bool", initial=True)
)
        mod.state_ops.append(
            isir.SpecStateOp(state_name="count", kind="register", data_type="bits<16>", initial=42)
)
        mod.rule_ops.append(
            isir.SpecRuleOp(rule_name="nop", condition="true", actions=[])
)
        coq = _generate_coq_design(mod, {})
        assert "Bits.of_nat 1 1" in coq
        assert "Bits.of_nat 16 42" in coq

    def test_parameterised_design(self):
        mod = _make_spec_module("param", {"W": {"default": 16}})
        mod.state_ops.append(
            isir.SpecStateOp(state_name="x", kind="register", data_type="bits<W>", initial=0)
)
        mod.rule_ops.append(
            isir.SpecRuleOp(rule_name="inc", condition="true", actions=["(write x (add (read x) 1))"])
)
        coq = _generate_coq_design(mod, {"W": 16})
        assert "bits_t 16" in coq

    def test_empty_design(self):
        mod = _make_spec_module("empty")
        coq = _generate_coq_design(mod, {})
        assert "Inductive reg_t :=" in coq
        assert "Inductive rule_name_t :=" in coq
        assert "Extraction" in coq
        assert "Dummy" in coq


class TestConvert:
    def _make_mod(self, name="test_design"):
        mod = _make_spec_module(name)
        mod.state_ops.append(
            isir.SpecStateOp(state_name="cnt", kind="register", data_type="bits<8>", initial=0)
)
        mod.rule_ops.append(
            isir.SpecRuleOp(rule_name="inc", condition="true",
                               actions=["(write cnt (add (read cnt) 1))"])
)
        return mod

    @patch("subprocess.run")
    @patch("pathlib.Path.read_text", return_value="module test_design(); endmodule")
    @patch("pathlib.Path.exists", return_value=True)
    @patch("isir.lowering.koika_to_rtl._find_compiler", return_value=Path("/fake/koika"))
    @patch("isir.lowering.koika_to_rtl._find_or_build_koika_coq_path", return_value=("/fake/coq", "-Q"))
    def test_successful_conversion(self, mock_coq, mock_compiler, mock_exists, mock_read, mock_run):
        mod = self._make_mod()
        mock_run.return_value = MagicMock(returncode=0)
        container = convert(mod, Path("/tmp/output"))
        assert isinstance(container, rtl.RTLModuleContainer)
        assert container.design_name == "test_design"

    @patch("subprocess.run")
    @patch("pathlib.Path.exists", return_value=True)
    @patch("isir.lowering.koika_to_rtl._find_compiler", return_value=Path("/fake/koika"))
    @patch("isir.lowering.koika_to_rtl._find_or_build_koika_coq_path", return_value=("/fake/coq", "-Q"))
    def test_coqc_error_raises(self, mock_coq, mock_compiler, mock_exists, mock_run):
        mod = self._make_mod()
        mock_run.side_effect = subprocess.CalledProcessError(1, "coqc", stderr="coqc error message")
        with pytest.raises(KoikaToRTLError, match="Coq compilation failed"):
            convert(mod, Path("/tmp/output"))

    @patch("subprocess.run")
    @patch("pathlib.Path.read_text", return_value="module test_design(); endmodule")
    @patch("pathlib.Path.exists", return_value=True)
    @patch("isir.lowering.koika_to_rtl._find_compiler", return_value=Path("/fake/koika"))
    @patch("isir.lowering.koika_to_rtl._find_or_build_koika_coq_path", return_value=("/fake/coq", "-Q"))
    def test_cuttlec_error_raises(self, mock_coq, mock_compiler, mock_exists, mock_read, mock_run):
        mod = self._make_mod()
        mock_run.side_effect = [
            MagicMock(returncode=0),
            subprocess.CalledProcessError(1, "cuttlec", stderr="cuttlec error")
        ]
        with pytest.raises(KoikaToRTLError, match="Kōika compilation failed"):
            convert(mod, Path("/tmp/output"))

    @patch("subprocess.run", side_effect=subprocess.TimeoutExpired("cmd", 300, output=b"", stderr=b""))
    @patch("pathlib.Path.exists", return_value=True)
    @patch("isir.lowering.koika_to_rtl._find_compiler", return_value=Path("/fake/koika"))
    @patch("isir.lowering.koika_to_rtl._find_or_build_koika_coq_path", return_value=("/fake/coq", "-Q"))
    def test_timeout_raises(self, mock_coq, mock_compiler, mock_exists, mock_run):
        mod = self._make_mod()
        with pytest.raises(subprocess.TimeoutExpired, match="cmd"):
            convert(mod, Path("/tmp/output"))


def test_try_find_koika_coq_path_rejects_nonexistent_dir():
    """A missing Koika dir must yield (None, None) without invoking coqc.

    coqc only warns about a missing `-Q` directory and can still return rc=0
    when the opam switch provides the Koika libs, which used to report a
    phantom library path.
    """
    from isir.lowering.koika_to_rtl import _try_find_koika_coq_path
    assert _try_find_koika_coq_path("/nonexistent/koika/root") == (None, None)


def test_find_or_build_raises_actionable_error_for_missing_dir():
    """A missing Koika checkout must raise guidance, not a shell failure."""
    from isir.lowering.koika_to_rtl import _find_or_build_koika_coq_path
    with pytest.raises(KoikaToRTLError, match="does not exist"):
        _find_or_build_koika_coq_path("/nonexistent/koika/root")


def test_register_named_r_does_not_collide():
    """A register literally named `r` used to produce a constructor `R` that
    collided with the type-function definition (Coq: "R already exists")."""
    mod = isir.SpecModule(name="edge")
    mod.state_ops = [isir.SpecStateOp(state_name="r", kind="register", data_type="bits<5>", initial=0)]
    mod.rule_ops = [isir.SpecRuleOp(rule_name="tick", condition="true", actions=["(write r 1)"])]
    coq = _generate_coq_design(mod, {})
    assert "| Reg_R" in coq
    assert "Definition RegT (reg : reg_t)" in coq
    assert "Definition R " not in coq
    assert "koika_reg_types := RegT" in coq


def test_signed_type_width():
    """`signed<bits<N>>` must parse to N, not silently default to 32."""
    assert koika_to_rtl._koika_width("signed<bits<16>>") == 16
    assert koika_to_rtl._koika_width("bits<8>") == 8


def test_negative_literal_two_complement():
    """Negative literals emit their two's-complement pattern, not `32`d-32768`."""
    assert koika_to_rtl._coq_bits_expr(-32768, {}, 32) == "|32`d4294934528|"


def test_negative_initial_two_complement():
    """Negative register initials emit the wrapped bit pattern (RTL-faithful)."""
    mod = isir.SpecModule(name="edge")
    mod.state_ops = [isir.SpecStateOp(state_name="acc", kind="register", data_type="bits<16>", initial=-1)]
    coq = _generate_coq_design(mod, {})
    assert "(Bits.of_nat 16 65535)" in coq


def test_unsupported_op_warns_reduced_design(caplog):
    """Dropping a rule/action for unsupported ops must warn loudly."""
    import logging
    mod = isir.SpecModule(name="edge")
    mod.state_ops = [isir.SpecStateOp(state_name="y", kind="register", data_type="bits<8>", initial=0)]
    mod.state_ops.append(isir.SpecStateOp(
        state_name="m", kind="memory", data_type={"type": "memory", "elem": "bits<8>", "depth": 16}))
    mod.rule_ops = [isir.SpecRuleOp(rule_name="ld", condition="true", actions=["(write y (mem_read m 0))"])]
    with caplog.at_level(logging.WARNING):
        _generate_coq_design(mod, {})
    assert any("REDUCED" in r.message for r in caplog.records)


def test_option_a_memory_lowering_gate_and_code(monkeypatch):
    """ISIR_KOIKA_MEMORY=1 lets Kōika lower mem_read/mem_write to array_t ops."""
    from isir.utils.expr import parse_sexpr

    mod = isir.SpecModule(name="memopt")
    mod.state_ops = [
        isir.SpecStateOp(state_name="ptr", kind="register", data_type="bits<2>", initial=0),
        isir.SpecStateOp(state_name="y", kind="register", data_type="bits<8>", initial=0),
        isir.SpecStateOp(state_name="m", kind="memory",
                         data_type={"type": "memory", "elem": "bits<8>", "depth": 4}),
    ]
    mod.rule_ops = [isir.SpecRuleOp(rule_name="st", condition="true",
                                    actions=["(mem_write m (read ptr) 5)",
                                             "(write y (mem_read m (read ptr)))"])]
    assert koika_to_rtl._has_unsupported_ops(parse_sexpr("(mem_read m (read ptr))"))
    assert koika_to_rtl._has_unsupported_ops(parse_sexpr("(mem_write m (read ptr) 5)"))

    monkeypatch.setattr(koika_to_rtl, "_ENABLE_MEMORY_LOWERING", True)
    assert not koika_to_rtl._has_unsupported_ops(parse_sexpr("(mem_read m (read ptr))"))
    coq = _generate_coq_design(mod, {})
    assert "| Reg_M => bits_t 32" in coq
    assert "read0(Reg_M) [" in coq
    assert "(! (|32`d255|" in coq


def test_differential_memory_compare_only_with_option_a(monkeypatch):
    """The differential testbench compares memories only when Option A is on."""
    from isir.lowering import rtl_differential as rd

    mod = isir.SpecModule(name="memdiff")
    mod.state_ops = [
        isir.SpecStateOp(state_name="ptr", kind="register", data_type="bits<2>", initial=0),
        isir.SpecStateOp(state_name="m", kind="memory",
                         data_type={"type": "memory", "elem": "bits<8>", "depth": 4}),
    ]
    mod.rule_ops = [isir.SpecRuleOp(rule_name="st", condition="true",
                                    actions=["(mem_write m (read ptr) 5)"])]
    tb_off = rd._generate_testbench(mod, "sh", "lg", 2, 0)
    assert "short_path.m[" not in tb_off
    monkeypatch.setenv("ISIR_KOIKA_MEMORY", "1")
    tb_on = rd._generate_testbench(mod, "sh", "lg", 2, 0)
    assert "short_path.m[0]" in tb_on and "long_path.Reg_M[" in tb_on


def test_shift_ops_lower_to_koika_dsl():
    """shl/shr (and their lshift/rshift aliases) map to << / >>, ashr to >>>."""
    from isir.utils.expr import parse_sexpr
    from isir.lowering.koika_to_rtl import _coq_bits_expr, _infer_expr_width, _reg_ctor
    w = {_reg_ctor("x"): 8}
    assert _coq_bits_expr(parse_sexpr("(shl (read x) 2)"), w, 8) == "(read0(Reg_X) << |8`d2|)"
    assert _coq_bits_expr(parse_sexpr("(shr (read x) 2)"), w, 8) == "(read0(Reg_X) >> |8`d2|)"
    assert _coq_bits_expr(parse_sexpr("(ashr (read x) 1)"), w, 8) == "(read0(Reg_X) >>> |8`d1|)"
    assert _coq_bits_expr(parse_sexpr("(lshift (read x) 1)"), w, 8) == "(read0(Reg_X) << |8`d1|)"
    assert _coq_bits_expr(parse_sexpr("(rshift (read x) 1)"), w, 8) == "(read0(Reg_X) >> |8`d1|)"
    assert _infer_expr_width(parse_sexpr("(shl (read x) 7)"), w) == 8
    assert not koika_to_rtl._has_unsupported_ops(parse_sexpr("(ashr (read x) 1)"))


def test_32bit_width_inference_not_treated_as_unknown():
    """A real 32-bit operand must not be filtered out as the 'unknown default'
    (regression: `(add (read x) 1)` on a 32-bit register inferred width 1)."""
    from isir.utils.expr import parse_sexpr
    from isir.lowering.koika_to_rtl import _coq_bits_expr, _infer_expr_width, _reg_ctor
    w = {_reg_ctor("x"): 32}
    assert _infer_expr_width(parse_sexpr("(add (read x) 1)"), w) == 32
    assert _coq_bits_expr(parse_sexpr("(add (read x) 1)"), w, 32) == "(read0(Reg_X) + |32`d1|)"


def test_concat_lowering_and_width():
    """(concat hi lo [lw]) lowers to Kōika's `++` with width hi+lw (default lw=8)."""
    from isir.utils.expr import parse_sexpr
    from isir.lowering.koika_to_rtl import _coq_bits_expr, _infer_expr_width, _reg_ctor
    w = {_reg_ctor("a"): 4, _reg_ctor("b"): 4, _reg_ctor("x"): 8}
    e = parse_sexpr("(concat (read a) (read b) 4)")
    assert _infer_expr_width(e, w) == 8
    assert _coq_bits_expr(e, w, 8) == "(read0(Reg_A) ++ read0(Reg_B))"
    e2 = parse_sexpr("(concat (read a) (read b))")
    assert _infer_expr_width(e2, w) == 12


def test_slice_width_inference_uses_declared_bounds():
    """Regression: _infer_expr_width(slice) indexed expr[1] (the subject) instead
    of the high bound, so slices always fell back to width 32."""
    from isir.utils.expr import parse_sexpr
    from isir.lowering.koika_to_rtl import _infer_expr_width, _reg_ctor
    w = {_reg_ctor("x"): 8}
    assert _infer_expr_width(parse_sexpr("(slice (read x) 7 4)"), w) == 4


def test_differential_state_compare_normalizes_short_x_to_zero(monkeypatch):
    from isir.lowering import rtl_differential as rd

    mod = isir.SpecModule(name="xtest")
    mod.state_ops = [isir.SpecStateOp(state_name="d", kind="register", data_type="bits<8>", initial=0)]
    tb = rd._generate_testbench(mod, "sh", "lg", 2, 0)
    assert "((^short_path.d === 1'bx) ? 0 : short_path.d)" in tb


def test_option_a_skips_unreferenced_memory_states(monkeypatch):
    """With Option A on, only memories referenced by rules/properties get an
    array_t register (an unused 1024-entry array otherwise costs >300 s)."""
    from isir.lowering import koika_to_rtl as k

    mod = isir.SpecModule(name="memref")
    mod.state_ops = [
        isir.SpecStateOp(state_name="ptr", kind="register", data_type="bits<2>", initial=0),
        isir.SpecStateOp(state_name="used", kind="memory",
                         data_type={"type": "memory", "elem": "bits<8>", "depth": 4}),
        isir.SpecStateOp(state_name="unused", kind="memory",
                         data_type={"type": "memory", "elem": "bits<8>", "depth": 4}),
    ]
    mod.rule_ops = [isir.SpecRuleOp(rule_name="st", condition="true",
                                    actions=["(mem_write used (read ptr) 5)"])]
    monkeypatch.setattr(k, "_ENABLE_MEMORY_LOWERING", True)
    assert k._memory_state_referenced(mod, "used")
    assert not k._memory_state_referenced(mod, "unused")
    coq = _generate_coq_design(mod, {})
    assert "| Reg_Used => bits_t 32" in coq
    assert "Reg_Unused" not in coq


def test_lowering_diagnostics_record_dropped_mem_read():
    """A dropped rule/write is recorded as a structured lowering diagnostic."""
    from isir.lowering import koika_to_rtl as k

    mod = isir.SpecModule(name="vacd")
    mod.state_ops = [
        isir.SpecStateOp(state_name="c", kind="register", data_type="bits<4>", initial=0),
        isir.SpecStateOp(state_name="m", kind="memory",
                         data_type={"type": "memory", "elem": "bits<8>", "depth": 4}),
    ]
    mod.rule_ops = [isir.SpecRuleOp(rule_name="r", condition="true",
                                    actions=["(write c (mem_read m 0))"])]
    k._generate_coq_design(mod, {})
    diags = k.get_lowering_diagnostics()
    assert diags and any(d.op == "mem_read" for d in diags)
    d = diags[0]
    assert d.design == "vacd" and d.kind == "rule_dropped"
    assert d.item == "r:c"
    assert d.reason

    clean = isir.SpecModule(name="clean")
    clean.state_ops = [isir.SpecStateOp(state_name="c", kind="register",
                                        data_type="bits<4>", initial=0)]
    clean.rule_ops = [isir.SpecRuleOp(rule_name="r", condition="true",
                                      actions=["(write c (add (read c) 1))"])]
    k._generate_coq_design(clean, {})
    assert k.get_lowering_diagnostics() == []


def test_rtl_container_carries_lowering_diagnostics():
    """Lowering diagnostics are attached to the conversion result."""
    from isir.dialects import rtl
    c = rtl.RTLModuleContainer()
    assert c.diagnostics == []


def test_merged_action_uses_flat_uprogn():
    """Writes must be combined as a flat UProgn list, not a nested USeq chain."""
    from isir.lowering.koika_to_rtl import _merged_action

    out = _merged_action(["write0(A, eA)", "write0(B, eB)", "write0(C, eC)"])
    assert out == "USugar (UProgn [{{ write0(A, eA) }}; {{ write0(B, eB) }}; {{ write0(C, eC) }}])"
    # single action still works
    assert _merged_action(["write0(A, eA)"]) == "USugar (UProgn [{{ write0(A, eA) }}])"


def test_fold_nat_succ_chains(tmp_path):
    """Succ chains fold to ints; succ applied to a variable is left alone."""
    from isir.lowering.koika_to_rtl import _fold_nat_succ_chains

    ml = tmp_path / "x.ml"
    ml.write_text(
        "Bits.of_N (Stdlib.Int.succ (Stdlib.Int.succ (Stdlib.Int.succ 0))) "
        "((fun p->2*p) 1)\n"
        "let length = function [] -> 0 | _ :: l' -> Stdlib.Int.succ (length l')\n"
    )
    _fold_nat_succ_chains(ml)
    out = ml.read_text()
    assert "Bits.of_N (3)" in out
    assert "Stdlib.Int.succ (length l')" in out  # untouched (variable arg)
    assert "Stdlib.Int.succ (Stdlib.Int.succ" not in out  # no chain remains


def test_normalize_ocaml5_compat(tmp_path):
    """Pervasives.X is rewritten to Stdlib.X (OCaml 5 dropped Pervasives)."""
    from isir.lowering.koika_to_rtl import _normalize_ocaml5_compat

    ml = tmp_path / "x.ml"
    ml.write_text("let a = Pervasives.succ 1\nlet b = Stdlib.Int.succ 2\n")
    _normalize_ocaml5_compat(ml)
    out = ml.read_text()
    assert "Pervasives." not in out
    assert "Stdlib.succ 1" in out
    assert "Stdlib.Int.succ 2" in out  # untouched


def test_find_ocaml5_toolchain(monkeypatch, tmp_path):
    """KOIKA5_DIR enables the OCaml 5.x toolchain; unset disables it."""
    from isir.lowering.koika_to_rtl import _find_ocaml5_toolchain

    monkeypatch.delenv("KOIKA5_DIR", raising=False)
    assert _find_ocaml5_toolchain() is None

    # a dir without the cuttlec binary -> still None
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("KOIKA5_DIR", str(empty))
    assert _find_ocaml5_toolchain() is None

    # a dir with the expected layout -> returns a (cuttlec, env_prefix) pair
    d = tmp_path / "koika5"
    (d / "_build/default/ocaml").mkdir(parents=True)
    (d / "_build/install/default/lib").mkdir(parents=True)
    (d / "_build/default/ocaml/cuttlec.exe").write_text("")
    monkeypatch.setenv("KOIKA5_DIR", str(d))
    monkeypatch.setenv("OPAM5_ROOT", "/tmp/opam5")
    monkeypatch.setenv("OPAM5_SWITCH", "ocaml5")
    result = _find_ocaml5_toolchain()
    assert result is not None
    cuttlec, env_prefix = result
    assert cuttlec.endswith("cuttlec.exe")
    assert "--switch=ocaml5" in env_prefix
    assert str(d / "_build/install/default/lib") in env_prefix
