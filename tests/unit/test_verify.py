# tests/unit/test_verify.py
#
# Unit tests for the `isir verify` CLI command.
# Updated for new ablation flags, output_format, and ProofObligationResult.
# Also updated to include `show_proof` in Namespace objects used by _finish_summary.

import json
import sys
import argparse
import pytest
from pathlib import Path
from unittest.mock import patch, MagicMock, call
from isir.cli.verify import (
    verify_spec,
    _setup_arg_parser,
    _canonical_backend,
    _finish_summary,
    _extract_acl2_statement,
    _safe_register_evidence,
    _safe_register_mc_evidence,
    _generate_acl2_from_module
)
from isir.verification.proof.proof import ProofResult
from isir.verification.proof.proof_skill import LLMProofSkill
from isir.verification.model_checker import ModelCheckError
from isir.utils.result_types import ProofObligationResult, Status


def _make_minimal_spec_module(name="test"):
    from isir.dialects.isir import SpecModule, SpecStateOp, SpecRuleOp, SpecPropertyOp
    mod = SpecModule(name=name)
    mod.state_ops.append(
        SpecStateOp(state_name="x", kind="register", data_type="bits<8>", initial=0)
)
    mod.rule_ops.append(SpecRuleOp(rule_name="nop", condition="true", actions=[]))
    mod.property_ops.append(
        SpecPropertyOp(
            prop_name="simple_prop",
            kind="safety",
            expression={"kind": "always", "operand": "(eq (read x) 0)"},
)
)
    return mod


class TestCanonicalBackend:
    def test_koika_variants(self):
        assert _canonical_backend("koika") == "koika"
        assert _canonical_backend("kōika") == "koika"
        assert _canonical_backend("KOIKA") == "koika"
        assert _canonical_backend("koik") == "koika"

    def test_acl2(self):
        assert _canonical_backend("acl2") == "acl2"
        assert _canonical_backend("ACL2") == "acl2"

    def test_model_checking(self):
        assert _canonical_backend("model_checking") == "model_checking"
        assert _canonical_backend("modelchecking") == "model_checking"
        assert _canonical_backend("mc") == "model_checking"

    def test_none(self):
        assert _canonical_backend(None) is None
        assert _canonical_backend("unknown") is None


class TestVerifyTheoremProving:
    @patch("isir.cli.verify.LLMProofSkill")
    @patch("isir.cli.verify.convert_ast_to_isir_module")
    @patch("isir.cli.verify.parse_isir")
    @patch("isir.cli.verify.validate_isir_file")
    @patch(
        "isir.cli.verify.load_config",
        return_value={
            "directories": {"build": "build"},
            "provers": {"koika": {"prove": {}}},
            "proof": {"perf": {"enabled": False}}
        }
)
    def test_koika_proof_passes(
        self, mock_cfg, mock_val, mock_parse, mock_conv, mock_skill, tmp_path
):
        mod = _make_minimal_spec_module()
        mod.proof_obligations = [
            {"property": "simple_prop", "engine": "theorem_proving", "backend": "koika"}
        ]
        mock_conv.return_value = mod
        mock_ast = MagicMock()
        mock_ast.module = MagicMock()
        mock_parse.return_value = mock_ast

        mock_skill_instance = MagicMock()
        mock_skill.return_value = mock_skill_instance
        mock_skill_instance.prove.return_value = ProofResult(
            success=True, proof_script="Proof. trivial. Qed."
)

        with patch("pathlib.Path.exists", return_value=True), patch(
            "pathlib.Path.read_text", return_value="dummy"
):
            args = argparse.Namespace(
                input=str(tmp_path / "test.isir"),
                backend=None,
                out_dir=str(tmp_path),
                max_attempts=None,
                report=None,
                no_llm=False,
                show_proof=False,
                debug=False,
                perf=False,
                no_perf=False,
                perf_stats=False,
                dry_run=False,
                no_pareto=False,
                no_trace_alignment=False,
                no_reflection=False,
                output_format="text"
)
            ret = verify_spec(args)

        assert ret == 0
        mock_skill_instance.prove.assert_called_once()

    @patch("isir.cli.verify.LLMProofSkill")
    @patch("isir.cli.verify.convert_ast_to_isir_module")
    @patch("isir.cli.verify.parse_isir")
    @patch("isir.cli.verify.validate_isir_file")
    @patch(
        "isir.cli.verify.load_config",
        return_value={
            "directories": {"build": "build"},
            "provers": {"koika": {"prove": {}}},
            "proof": {"perf": {"enabled": False}},
        }
)
    def test_koika_proof_fails(
        self, mock_cfg, mock_val, mock_parse, mock_conv, mock_skill, tmp_path
):
        mod = _make_minimal_spec_module()
        mod.proof_obligations = [
            {"property": "simple_prop", "engine": "theorem_proving", "backend": "koika"}
        ]
        mock_conv.return_value = mod
        mock_parse.return_value = MagicMock(module=MagicMock())

        mock_skill_instance = MagicMock()
        mock_skill.return_value = mock_skill_instance
        mock_skill_instance.prove.return_value = ProofResult(
            success=False, error_message="proof failed"
)

        with patch("pathlib.Path.exists", return_value=True):
            args = argparse.Namespace(
                input=str(tmp_path / "test.isir"),
                backend=None,
                out_dir=str(tmp_path),
                max_attempts=None,
                report=None,
                no_llm=False,
                show_proof=False,
                debug=False,
                perf=False,
                no_perf=False,
                perf_stats=False,
                dry_run=False,
                no_pareto=False,
                no_trace_alignment=False,
                no_reflection=False,
                output_format="text"
)
            ret = verify_spec(args)

        assert ret == 1

    @patch("isir.cli.verify.LLMProofSkill")
    @patch("isir.cli.verify.convert_ast_to_isir_module")
    @patch("isir.cli.verify.parse_isir")
    @patch("isir.cli.verify.validate_isir_file")
    @patch(
        "isir.cli.verify.load_config",
        return_value={
            "directories": {"build": "build"},
            "provers": {"koika": {"prove": {}}},
            "proof": {"perf": {"enabled": False}},
        },
)
    def test_backend_filtering(
        self, mock_cfg, mock_val, mock_parse, mock_conv, mock_skill, tmp_path
):
        mod = _make_minimal_spec_module()
        mod.proof_obligations = [
            {"property": "prop_a", "engine": "theorem_proving", "backend": "koika"},
            {"property": "prop_b", "engine": "theorem_proving", "backend": "acl2"},
        ]
        mock_conv.return_value = mod
        mock_parse.return_value = MagicMock(module=MagicMock())

        mock_skill_instance = MagicMock()
        mock_skill.return_value = mock_skill_instance
        mock_skill_instance.prove.return_value = ProofResult(success=True)

        with patch("pathlib.Path.exists", return_value=True):
            args = argparse.Namespace(
                input=str(tmp_path / "test.isir"),
                backend="koika",
                out_dir=str(tmp_path),
                max_attempts=None,
                report=None,
                no_llm=False,
                show_proof=False,
                debug=False,
                perf=False,
                no_perf=False,
                perf_stats=False,
                dry_run=False,
                no_pareto=False,
                no_trace_alignment=False,
                no_reflection=False,
                output_format="text"
)
            verify_spec(args)

        assert mock_skill_instance.prove.call_count == 1
        called_prop = mock_skill_instance.prove.call_args[0][0]["property"]
        assert called_prop == "prop_a"


class TestVerifyModelChecking:
    @pytest.fixture(autouse=True)
    def _patch_last_lowered(self):
        # The non-vacuity guard reads koika_to_rtl's global last-lowered rule
        # count, which is 0 in an isolated unit run -> "vacuous design".  Pin it
        # non-zero so the guard passes deterministically.
        with patch("isir.lowering.koika_to_rtl.get_last_lowered_rule_count",
                   return_value=1):
            yield

    @patch("isir.cli.verify.run_model_check")
    @patch("isir.cli.verify.koika_to_rtl_convert")
    @patch("isir.cli.verify.convert_ast_to_isir_module")
    @patch("isir.cli.verify.parse_isir")
    @patch("isir.cli.verify.validate_isir_file")
    @patch(
        "isir.cli.verify.load_config",
        return_value={
            "directories": {"build": "build"},
            "verification": {"bmc_max_depth": 100, "mc_prover": "bmc"},
            "proof": {"perf": {"enabled": False}},
        }
)
    def test_mc_passes(
        self,
        mock_cfg,
        mock_val,
        mock_parse,
        mock_conv,
        mock_rtl,
        mock_mc,
        tmp_path
):
        mod = _make_minimal_spec_module()
        mod.proof_obligations = [
            {"property": "simple_prop", "engine": "model_checking", "backend": None}
        ]
        mock_conv.return_value = mod
        mock_parse.return_value = MagicMock(module=MagicMock())

        rtl_file = tmp_path / "rtl" / "test.v"
        rtl_file.parent.mkdir(parents=True)
        rtl_file.write_text("module test;\nendmodule\n")
        mock_rtl.return_value = MagicMock()
        with patch("pathlib.Path.exists", side_effect=lambda: True), patch(
            "pathlib.Path.read_text", return_value="module test;\nendmodule\n"
), patch("shutil.which", return_value="/usr/bin/sby"):
            mock_mc.return_value = {
                "success": True,
                "status": "proved",
                "counterexample_trace": None,
                "output": "",
                "error": None
            }

            args = argparse.Namespace(
                input=str(tmp_path / "test.isir"),
                backend="model_checking",
                out_dir=str(tmp_path),
                max_attempts=None,
                report=None,
                no_llm=False,
                show_proof=False,
                debug=False,
                perf=False,
                no_perf=False,
                perf_stats=False,
                dry_run=False,
                no_pareto=False,
                no_trace_alignment=False,
                no_reflection=False,
                output_format="text"
)
            ret = verify_spec(args)

        assert ret == 0
        mock_mc.assert_called_once()

    @patch("isir.cli.verify.run_model_check")
    @patch("isir.cli.verify.koika_to_rtl_convert")
    @patch("isir.cli.verify.convert_ast_to_isir_module")
    @patch("isir.cli.verify.parse_isir")
    @patch("isir.cli.verify.validate_isir_file")
    @patch(
        "isir.cli.verify.load_config",
        return_value={
            "directories": {"build": "build"},
            "verification": {"bmc_max_depth": 100, "mc_prover": "bmc"},
            "proof": {"perf": {"enabled": False}},
        }
)
    def test_mc_counterexample(
        self,
        mock_cfg,
        mock_val,
        mock_parse,
        mock_conv,
        mock_rtl,
        mock_mc,
        tmp_path
):
        mod = _make_minimal_spec_module()
        mod.proof_obligations = [
            {"property": "simple_prop", "engine": "model_checking", "backend": None}
        ]
        mock_conv.return_value = mod
        mock_parse.return_value = MagicMock(module=MagicMock())

        trace_path = tmp_path / "trace.vcd"
        trace_path.write_text("dummy trace")
        mock_mc.return_value = {
            "success": False,
            "status": "disproved",
            "counterexample_trace": trace_path,
            "output": "",
            "error": None
        }

        with patch("pathlib.Path.exists", side_effect=lambda: True), patch(
            "pathlib.Path.read_text", return_value="module test;\nendmodule\n"
):
            args = argparse.Namespace(
                input=str(tmp_path / "test.isir"),
                backend="model_checking",
                out_dir=str(tmp_path),
                max_attempts=None,
                report=None,
                no_llm=False,
                show_proof=False,
                debug=False,
                perf=False,
                no_perf=False,
                perf_stats=False,
                dry_run=False,
                no_pareto=False,
                no_trace_alignment=False,
                no_reflection=False,
                output_format="text"
)
            ret = verify_spec(args)

        assert ret == 1

    @patch("isir.cli.verify.run_model_check", side_effect=ModelCheckError("tool not found"))
    @patch("isir.cli.verify.koika_to_rtl_convert")
    @patch("isir.cli.verify.convert_ast_to_isir_module")
    @patch("isir.cli.verify.parse_isir")
    @patch("isir.cli.verify.validate_isir_file")
    @patch(
        "isir.cli.verify.load_config", return_value={"directories": {"build": "build"}}
)
    def test_mc_tool_error(
        self,
        mock_cfg,
        mock_val,
        mock_parse,
        mock_conv,
        mock_rtl,
        mock_mc,
        tmp_path
):
        mod = _make_minimal_spec_module()
        mod.proof_obligations = [
            {"property": "simple_prop", "engine": "model_checking", "backend": None}
        ]
        mock_conv.return_value = mod
        mock_parse.return_value = MagicMock(module=MagicMock())

        with patch("pathlib.Path.exists", side_effect=lambda: True), patch(
            "pathlib.Path.read_text", return_value="module test;\nendmodule\n"
):
            args = argparse.Namespace(
                input=str(tmp_path / "test.isir"),
                backend="model_checking",
                out_dir=str(tmp_path),
                max_attempts=None,
                report=None,
                no_llm=False,
                show_proof=False,
                debug=False,
                perf=False,
                no_perf=False,
                perf_stats=False,
                dry_run=False,
                no_pareto=False,
                no_trace_alignment=False,
                no_reflection=False,
                output_format="text"
)
            ret = verify_spec(args)

        assert ret == 1

    @patch("isir.cli.verify.LLMProofSkill")
    @patch("isir.cli.verify.run_model_check")
    @patch("isir.cli.verify.koika_to_rtl_convert")
    @patch("isir.cli.verify.isir_to_koika_convert")
    @patch("isir.cli.verify.convert_ast_to_isir_module")
    @patch("isir.cli.verify.parse_isir")
    @patch("isir.cli.verify.validate_isir_file")
    @patch(
        "isir.cli.verify.load_config",
        return_value={
            "directories": {"build": "build"},
            "verification": {"bmc_max_depth": 100, "mc_prover": "bmc"},
            "proof": {"perf": {"enabled": False}},
        },
)
    def test_mixed_theorem_and_mc(
        self,
        mock_cfg,
        mock_val,
        mock_parse,
        mock_conv,
        mock_koika_conv,
        mock_rtl,
        mock_mc,
        mock_skill,
        tmp_path
):
        mod = _make_minimal_spec_module()
        mod.proof_obligations = [
            {"property": "simple_prop", "engine": "theorem_proving", "backend": "koika"},
            {"property": "simple_prop", "engine": "model_checking", "backend": None},
        ]
        mock_conv.return_value = mod
        mock_parse.return_value = MagicMock(module=MagicMock())
        mock_koika_conv.return_value = MagicMock()

        mock_skill_instance = MagicMock()
        mock_skill.return_value = mock_skill_instance
        mock_skill_instance.prove.return_value = ProofResult(
            success=True, proof_script="dummy"
)

        mock_mc.return_value = {
            "success": True,
            "status": "proved",
            "counterexample_trace": None,
            "output": "",
            "error": None,
        }

        with patch("pathlib.Path.exists", side_effect=lambda: True), patch(
            "pathlib.Path.read_text", return_value="module test;\nendmodule\n"
), patch("shutil.which", return_value="/usr/bin/sby"):
            args = argparse.Namespace(
                input=str(tmp_path / "test.isir"),
                backend=None,
                out_dir=str(tmp_path),
                max_attempts=None,
                report=None,
                no_llm=False,
                show_proof=False,
                debug=False,
                perf=False,
                no_perf=False,
                perf_stats=False,
                dry_run=False,
                no_pareto=False,
                no_trace_alignment=False,
                no_reflection=False,
                output_format="text",
)
            ret = verify_spec(args)

        assert ret == 0
        assert mock_skill_instance.prove.call_count == 1
        assert mock_mc.call_count == 1


    @patch("isir.cli.verify.LLMProofSkill")
    @patch("isir.cli.verify.run_model_check")
    @patch("isir.cli.verify.koika_to_rtl_convert")
    @patch("isir.cli.verify.isir_to_koika_convert")
    @patch("isir.cli.verify.convert_ast_to_isir_module")
    @patch("isir.cli.verify.parse_isir")
    @patch("isir.cli.verify.validate_isir_file")
    @patch(
        "isir.cli.verify.load_config",
        return_value={
            "directories": {"build": "build"},
            "verification": {"bmc_max_depth": 100, "mc_prover": "bmc"},
            "proof": {"perf": {"enabled": False}},
            "provers": {"koika": {"use_mc_lemmas": True}},
        },
)
    def test_mc_rtl_dir_created_when_prep_provides_rtl(
        self,
        mock_cfg,
        mock_val,
        mock_parse,
        mock_conv,
        mock_koika_conv,
        mock_rtl,
        mock_mc,
        mock_skill,
        tmp_path
):
        """Regression: with the MC-lemma prep path providing `rtl_file`, the
        per-property flow must still create `model_check/rtl` before writing
        `{design}_{prop}.v` (a missing mkdir caused ENOENT on clean trees)."""
        mod = _make_minimal_spec_module()
        mod.proof_obligations = [
            {"property": "simple_prop", "engine": "theorem_proving", "backend": "koika"},
            {"property": "simple_prop", "engine": "model_checking", "backend": None},
        ]
        mock_conv.return_value = mod
        mock_parse.return_value = MagicMock(module=MagicMock())
        mock_koika_conv.return_value = MagicMock()

        mock_skill_instance = MagicMock()
        mock_skill.return_value = mock_skill_instance
        mock_skill_instance.prove.return_value = ProofResult(
            success=True, proof_script="dummy"
)
        mock_mc.return_value = {
            "success": True,
            "status": "proved",
            "counterexample_trace": None,
            "output": "",
            "error": None,
        }

        with patch("pathlib.Path.exists", side_effect=lambda: True), patch(
            "pathlib.Path.read_text", return_value="module test;\nendmodule\n"
), patch("shutil.which", return_value="/usr/bin/sby"):
            args = argparse.Namespace(
                input=str(tmp_path / "test.isir"),
                backend=None,
                out_dir=str(tmp_path),
                max_attempts=None,
                report=None,
                no_llm=False,
                show_proof=False,
                debug=False,
                perf=False,
                no_perf=False,
                perf_stats=False,
                dry_run=False,
                no_pareto=False,
                no_trace_alignment=False,
                no_reflection=False,
                output_format="text",
)
            ret = verify_spec(args)

        assert ret == 0
        assert (tmp_path / "test" / "model_check" / "rtl").is_dir()
        assert mock_mc.call_count == 1


class TestReport:
    def test_report_file_written(self, tmp_path):
        results = [
            ProofObligationResult(
                property="p", status=Status.PASS, backend="koika"
)
        ]
        report_path = tmp_path / "report.json"
        args = argparse.Namespace(
            input=str(tmp_path / "test.isir"),
            backend=None,
            report=str(report_path),
            debug=False,
            output_format="text",
            show_proof=False
)
        _finish_summary(results, args)
        assert report_path.exists()
        data = json.loads(report_path.read_text())
        assert len(data["obligations"]) == 1
        assert data["obligations"][0]["status"] == "PASS"

    def test_summary_output(self, capsys):
        results = [
            ProofObligationResult(
                property="a", status=Status.PASS, backend="koika"
),
            ProofObligationResult(
                property="b", status=Status.FAIL, backend="acl2",
                error_message="error msg"
)
        ]
        args = argparse.Namespace(
            input="test.isir",
            backend=None,
            report=None,
            debug=False,
            output_format="text",
            show_proof=False
)
        ret = _finish_summary(results, args)
        captured = capsys.readouterr()
        assert "PASS: a (koika)" in captured.out
        assert "FAIL: b (acl2)" in captured.out
        assert ret == 1


def test_transition_property_sat_route_is_accepted(tmp_path):
    """A transition property is proved by the SMT two-state route.

    isir_to_assert intentionally has no SVA lowering for kind: transition, so
    the sby route can only produce the non-vacuity ERROR.  The sat verdict
    must stand without a dual-encoder cross-check (otherwise every transition
    obligation becomes a dual-encoder disagreement).
    """
    import yaml

    doc = yaml.safe_load(open("examples/counter/counter.isir"))
    doc["module"]["proof_obligations"].append(
        {"property": "count_increments", "status": "unproved",
         "engine": "model_checking"})
    p = tmp_path / "t.isir"
    p.write_text(yaml.safe_dump(doc, sort_keys=False))
    args = argparse.Namespace(
        input=str(p), backend="model_checking", out_dir=str(tmp_path),
        max_attempts=None, report=None, no_llm=True, show_proof=False,
        debug=False, perf=False, no_perf=True, perf_stats=False,
        dry_run=False, no_pareto=True, no_trace_alignment=True,
        no_reflection=True, output_format="text", mc_route="sat")
    assert verify_spec(args) == 0
