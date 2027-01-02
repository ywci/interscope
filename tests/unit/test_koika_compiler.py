# tests/unit/test_koika_compiler.py
#
# Unit tests for the Kōika compiler backend.
# Tests compiler path resolution and compile_ocaml_to_verilog functionality.

import json as real_json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from isir.backends.koika_compiler import (
    _find_compiler,
    compile_ocaml_to_verilog,
    KoikaCompilationError
)
from isir.dialects.rtl import RTLModuleContainer


class TestFindCompiler(unittest.TestCase):
    """Tests for _find_compiler path resolution."""

    @patch("pathlib.Path.exists", return_value=True)
    def test_explicit_path_exists(self, mock_exists):
        """If an explicit path is given and exists, return it."""
        result = _find_compiler(koika_path="/custom/path/koika")
        self.assertEqual(result, Path("/custom/path/koika"))

    @patch("pathlib.Path.exists", return_value=False)
    def test_explicit_path_not_exists_raises(self, mock_exists):
        """If an explicit path is given but doesn't exist, raise error."""
        with self.assertRaises(KoikaCompilationError) as ctx:
            _find_compiler(koika_path="/nonexistent/koika")
        self.assertIn("not found at", str(ctx.exception))

    @patch("shutil.which", return_value="/usr/local/bin/koika")
    @patch("pathlib.Path.exists", return_value=False)
    def test_found_on_path(self, mock_exists, mock_which):
        """If koika is found on PATH, return that path."""
        result = _find_compiler(koika_path=None)
        self.assertEqual(result, Path("/usr/local/bin/koika"))

    @patch("shutil.which", return_value=None)
    @patch.object(Path, "exists", side_effect=[False, False, False, True])
    def test_found_in_common_location(self, mock_exists, mock_which):
        """If not on PATH, check common locations (repo wrapper, Kōika switch,
        default switch, then /usr/local/bin)."""
        result = _find_compiler(koika_path=None)
        self.assertEqual(result, Path("/usr/local/bin/koika"))

    @patch("shutil.which", return_value=None)
    @patch.object(Path, "exists", return_value=False)
    def test_not_found_anywhere_raises(self, mock_exists, mock_which):
        """If not found on PATH or in common locations, raise error."""
        with self.assertRaises(KoikaCompilationError) as ctx:
            _find_compiler(koika_path=None)
        self.assertIn("Kōika compiler not found", str(ctx.exception))


class TestCompileOCamlToVerilog(unittest.TestCase):
    """Tests for compile_ocaml_to_verilog with mocked subprocess and compiler lookup."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.output_dir = Path(self.tmp_dir.name)
        self.design_name = "test_design"
        self.compiler_path = Path("/usr/bin/koika")

        self.ml_path = self.output_dir / f"{self.design_name}.ml"
        self.ml_path.write_text("(* dummy *)")

        self.verilog_path = self.output_dir / f"{self.design_name}.v"
        self.verilog_path.write_text("module test_design(); endmodule")

        self.mapping_path = self.output_dir / "mapping.json"
        self.mapping_path.write_text(real_json.dumps({"mapping": []}))

    def tearDown(self):
        self.tmp_dir.cleanup()

    @patch("isir.backends.koika_compiler._find_compiler")
    @patch("subprocess.run")
    def test_successful_compilation(self, mock_run, mock_find):
        mock_find.return_value = self.compiler_path
        mock_run.return_value.returncode = 0

        container = compile_ocaml_to_verilog(self.design_name, self.output_dir)

        self.assertIsInstance(container, RTLModuleContainer)
        self.assertEqual(container.design_name, self.design_name)

    @patch("isir.backends.koika_compiler._find_compiler")
    @patch("subprocess.run")
    def test_compiler_error_raises(self, mock_run, mock_find):
        mock_find.return_value = self.compiler_path
        mock_run.return_value.returncode = 1
        mock_run.return_value.stderr = "error message"

        with self.assertRaises(KoikaCompilationError) as ctx:
            compile_ocaml_to_verilog(self.design_name, self.output_dir)
        self.assertIn("Kōika compilation failed", str(ctx.exception))

    @patch("isir.backends.koika_compiler._find_compiler")
    @patch("subprocess.run", side_effect=subprocess.TimeoutExpired("cmd", 300, output=b"", stderr=b""))
    def test_timeout_raises(self, mock_run, mock_find):
        mock_find.return_value = self.compiler_path

        with self.assertRaises(KoikaCompilationError) as ctx:
            compile_ocaml_to_verilog(self.design_name, self.output_dir)
        self.assertIn("timed out", str(ctx.exception))

    @patch("isir.backends.koika_compiler._find_compiler")
    @patch("subprocess.run")
    def test_compiler_command_args(self, mock_run, mock_find):
        mock_find.return_value = self.compiler_path
        mock_run.return_value.returncode = 0

        compile_ocaml_to_verilog(self.design_name, self.output_dir)

        expected_cmd = [
            str(self.compiler_path),
            str(self.ml_path),
            "-T", "verilog",
            "-o", str(self.output_dir)
        ]
        mock_run.assert_called_once()
        actual_cmd = mock_run.call_args[0][0]
        # macOS: TMPDIR lives under /var, a symlink to /private/var; the
        # backend resolves paths, so compare canonical forms.
        self.assertEqual(
            [os.path.realpath(p) for p in actual_cmd],
            [os.path.realpath(p) for p in expected_cmd],
        )


def test_widened_write_clamps_to_register_width():
    """A 16-bit register written by an 18-bit sum renders with operands clamped
    to the register width (wrapping) — no `bits_t 16 vs 18` TypeMismatch."""
    from isir.lowering.koika_to_rtl import _coq_bits_expr
    from isir.lowering.koika_to_rtl import _reg_ctor
    from isir.utils.expr import parse_sexpr
    widths = {_reg_ctor("x"): 16}
    out = _coq_bits_expr(parse_sexpr("(add (read x) 131072)"), widths, 16)
    # both operands are 16-bit: the register read stays bare and the literal
    # renders as a wrapping 16-bit literal (`|16`d131072|`), so the sum is
    # well-sorted against the 16-bit register write.
    assert "(read0(Reg_X) + |16`d131072|)" in out


def test_diff_ops_enables_slice_and_mod_lowering():
    """diff_ops relaxes the long-path gate for slice/mod and lowers them."""
    from isir.lowering.koika_to_rtl import (
        _has_unsupported_ops, _coq_bits_expr, _reg_ctor,
    )
    from isir.utils.expr import parse_sexpr
    e = parse_sexpr("(slice (read x) 7 0)")
    assert _has_unsupported_ops(e)
    assert not _has_unsupported_ops(e, diff_ops=True)
    out = _coq_bits_expr(e, {_reg_ctor("x"): 8}, 4)
    assert "read0(Reg_X)" in out and ":+" in out
    m = parse_sexpr("(mod (read x) 16)")
    assert _has_unsupported_ops(m)
    assert not _has_unsupported_ops(m, diff_ops=True)
    out2 = _coq_bits_expr(m, {_reg_ctor("x"): 8}, 4)
    assert "read0(Reg_X)" in out2


def test_min_max_lowered_with_let_binding():
    """`min`/`max` lower to a `let`-bound comparison so a nested chain does not
    textually duplicate sub-expressions (which previously blew up the RTL)."""
    from isir.lowering.koika_to_rtl import _coq_bits_expr, _reg_ctor
    from isir.utils.expr import parse_sexpr
    widths = {_reg_ctor("x"): 8, _reg_ctor("y"): 8}
    out = _coq_bits_expr(parse_sexpr("(min (read x) (read y))"), widths, 8)
    assert "let x := read0(Reg_X) in let y := read0(Reg_Y)" in out
    assert "read0(Reg_X)" in out and "read0(Reg_Y)" in out
