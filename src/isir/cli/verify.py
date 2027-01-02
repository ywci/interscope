# src/isir/cli/verify.py
#
# CLI subcommand `verify` – runs proof obligations on a ISIR design
# using the selected backend (Kōika/Coq, ACL2, or model checking).
# For model checking, RTL and assertions are generated and verified
# with an external model checker (SymbiYosys / sby).
# If enabled in config, automatically splits monolithic ite‑rules
# before verification (see `split_monolithic_rules` in config.yaml).

import argparse
import copy
import sys
import json
import re
import time
from pathlib import Path
from typing import Dict, Any, List, Optional
from isir.parser.parser import parse_isir
from isir.parser.validator import validate_isir_file
from isir.lowering.ast_to_isir import convert_ast_to_isir_module
from isir.lowering.split_rules import split_rules
from isir.lowering.isir_to_koika import convert as isir_to_koika_convert
from isir.lowering.isir_to_acl2 import convert as isir_to_acl2_convert
from isir.lowering.isir_to_assert import convert as isir_to_assert_convert
from isir.lowering.assert_to_sva import convert as assert_to_sva_convert
from isir.lowering.assert_to_sva import convert_inline as assert_to_sva_convert_inline
from isir.lowering.koika_to_rtl import convert as koika_to_rtl_convert
from isir.verification.model_checker import (
    run_model_check, run_ic3_model_check, ModelCheckError,
)
from isir.utils.logger import setup_logging, get_logger
from isir.utils.config_loader import load_config, get_project_root, _validate_config
from isir.verification.proof.proof_skill import LLMProofSkill, ProofResult
from isir.verification.perf.perf_config import PERFConfig, validate_perf_against_config
from isir.verification.perf.perf_stats import PERFStats
from isir.verification.perf.perf_diagnostics import print_diagnostics  # NEW
from isir.utils.result_types import (
    VerificationReport,
    ProofObligationResult,
    Status,
)

logger = get_logger(__name__)


# A backend is a SET of provers {koika, acl2, mc}.  Combination names are
# order-insensitive (permutation-invariant): koika_acl2_mc == koika_mc_acl2 ==
# acl2_koika_mc == acl2_mc_koika == mc_koika_acl2 == mc_acl2_koika, and
# likewise koika_acl2 == acl2_koika, acl2_mc == mc_acl2, koika_mc == mc_koika.
_SINGLE_BACKENDS = {
    "koika": "koika",
    "acl2": "acl2",
    "model_checking": "model_checking",
    "modelchecking": "model_checking",
    "mc": "model_checking",
}
_PROVER_ORDER = ("koika", "acl2", "mc")
_PROVER_TO_SINGLE = {"koika": "koika", "acl2": "acl2", "mc": "model_checking"}


def _canonical_backend(backend: Optional[str]) -> Optional[str]:
    """Convert a backend string to a canonical form.

    Single: ``koika``, ``acl2``, ``model_checking``.
    Co-work: the sorted set of provers, joined by ``_``
    (``koika_acl2``, ``koika_mc``, ``acl2_mc``, ``koika_acl2_mc``).
    Order-insensitive; handles the macron spelling and hyphens.
    """
    if not backend:
        return None
    b = backend.lower().replace("ō", "o").replace("-", "_")
    if b in _SINGLE_BACKENDS:
        return _SINGLE_BACKENDS[b]
    if b in ("cowork", "co_work", "co-work"):
        return "koika_acl2"
    tokens = set()
    for tok in b.split("_"):
        if tok.startswith("koi"):
            tokens.add("koika")
        elif tok == "acl2":
            tokens.add("acl2")
        elif tok in ("mc", "model", "checking", "modelchecking"):
            tokens.add("mc")
    if not tokens:
        return None
    ordered = [t for t in _PROVER_ORDER if t in tokens]
    if len(ordered) == 1:
        return _PROVER_TO_SINGLE[ordered[0]]
    return "_".join(ordered)


def _backend_provers(canonical: Optional[str]) -> List[str]:
    """Return the ordered list of provers for a canonical backend."""
    return {
        "koika": ["koika"],
        "acl2": ["acl2"],
        "model_checking": ["mc"],
        "koika_acl2": ["koika", "acl2"],
        "koika_mc": ["koika", "mc"],
        "acl2_mc": ["acl2", "mc"],
        "koika_acl2_mc": ["koika", "acl2", "mc"],
    }.get(canonical, [])


def _effective_backend(canonical: Optional[str], no_cowork: bool, acl2_only: bool = False) -> Optional[str]:
    """Apply the single-backend ablation: downgrade a co-work backend to a
    single prover (Koika or ACL2)."""
    if no_cowork and canonical in ("koika_acl2", "koika_mc", "acl2_mc",
                                   "koika_acl2_mc"):
        return "koika"
    if acl2_only and canonical in ("koika_acl2", "koika_mc", "acl2_mc",
                                   "koika_acl2_mc"):
        return "acl2"
    return canonical


def _property_kind(spec_module, prop_name: str) -> Optional[str]:
    """Return the property's temporal-expression kind (e.g. 'always'), or None."""
    for prop in getattr(spec_module, "property_ops", []):
        if getattr(prop, "prop_name", "") == prop_name:
            expr = getattr(prop, "expression", {})
            return expr.get("kind") if isinstance(expr, dict) else None
    return None


def _setup_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="isir verify",
        description=(
            "Prove proof obligations in a ISIR design using theorem provers, "
            "model checking, or PERF (Proof tree Exploration with Reflective Feedback)."
)
)
    parser.add_argument("input", type=str, help="Path to the .isir file")
    parser.add_argument(
        "--backend", "-b",
        choices=["koika", "acl2", "model_checking",
                 "koika_acl2", "acl2_koika",
                 "koika_mc", "mc_koika",
                 "acl2_mc", "mc_acl2",
                 "koika_acl2_mc", "mc_koika_acl2"],
        default=None,
        help="Override backend for all obligations (otherwise uses obligation's backend)"
)
    parser.add_argument("--out-dir", "-o", type=str, default=None,
                        help="Output directory for generated proof artifacts (default: build/verify/<design>)")
    parser.add_argument("--max-attempts", type=int, default=None,
                        help="Maximum repair attempts (overrides config, theorem proving only)")
    parser.add_argument("--report", "-r", type=str, default=None,
                        help="Save verification report to this JSON file")
    parser.add_argument("--output-format", choices=["json", "text"], default="text",
                        help="Output format: json for structured data, text for summary (default: text)")
    parser.add_argument("--no-llm", action="store_true",
                        help="Disable LLM assistance (theorem proving only)")
    parser.add_argument("--show-proof", action="store_true",
                        help="Print the generated proof script for each successful obligation")

    parser.add_argument("--perf", action="store_true",
                        help="Enable PERF (Proof tree Exploration with Reflective Feedback)")
    parser.add_argument("--no-perf", action="store_true",
                        help="Disable PERF (fall back to greedy repair)")
    parser.add_argument("--search", choices=["linear", "perf", "mcts"], default=None,
                        help="Search strategy: linear (greedy), perf (PERF beam, default), mcts (MCTS)")
    parser.add_argument("--perf-stats", action="store_true",
                        help="Print PERF traversal statistics (nodes, depth, tokens, diagnostics)")
    parser.add_argument("--no-pareto", action="store_true",
                        help="Disable Pareto pruning (for ablation experiments)")
    parser.add_argument("--no-trace-alignment", action="store_true",
                        help="Disable trace alignment dimension (for ablation)")
    parser.add_argument("--no-reflection", action="store_true",
                        help="Disable reflection feedback (for ablation)")
    parser.add_argument("--no-skeleton", action="store_true",
                        help="Disable the recursive proof skeleton (for raw-LLM baselines)")
    parser.add_argument("--no-coqc-fallback", action="store_true",
                        help="Disable the deterministic coqc fallback (for pure-LLM baselines symmetric with MCTS)")
    parser.add_argument("--mc-lemmas", action="store_true",
                        help="Enable MC lemma injection (model-checking gating) for Koika (ablation)")
    parser.add_argument("--no-mc-lemmas", action="store_true",
                        help="Disable MC lemma injection (ablation)")
    parser.add_argument("--mc-prover", choices=["bmc", "induction", "abc_pdr", "ric3", "houdini"], default=None,
                        help="Model-checking prover: bmc | induction | abc_pdr (IC3/PDR) | ric3 (AIGER) | houdini (ISIR SAT-gate); also INTERSCOPE_MC_PROVER")
    parser.add_argument("--mc-route", choices=["sby", "sat"], default="sat",
                        help="Model-checking route: sat (SMT induction over the full design, memories included; falls back to sby when unsolvable, with dual-encoder agreement on sby-compatible designs) or sby (cuttlec-extracted RTL, drops unsupported ops with warnings)")
    parser.add_argument("--mc-inputs", choices=["free", "driven"], default="free",
                        help="Input environment for the sat route: free (sound, any input sequence) or driven (inputs pinned to all-ones, matching the sby route)")
    parser.add_argument("--no-cowork", action="store_true",
                        help="Disable the koika_acl2 co-work dispatch: downgrade to single-backend Koika (ablation)")
    parser.add_argument("--sat-gate", action="store_true",
                        help="Short-circuit inductive (always) obligations via the SAT gate before the ITP")
    parser.add_argument("--houdini-assembler", action="store_true", default=False,
                        help="Opt-in: Houdini lemma assembler after the gate returns PARK/FORWARD")
    parser.add_argument("--houdini-no-target-filter", action="store_true", default=False,
                        help="Experiment only: disable the assembler's target-entailment filter")
    parser.add_argument("--relative-induction", action="store_true", default=False,
                        help="Opt-in: COI-guided relative-induction decomposition (IND_STEP)")
    parser.add_argument("--relative-induction-memory", action="store_true", default=False,
                        help="Opt-in: allow relative induction on memory-bearing designs")
    parser.add_argument("--houdini-mode", choices=["classic_largest", "property_directed"],
                        default=None,
                        help="Houdini assembler mode (config default: property_directed)")
    parser.add_argument("--houdini-kill-switch", action="store_true", default=False,
                        help="Emergency kill switch for all Houdini paths")
    parser.add_argument("--acl2-only", action="store_true",
                        help="Downgrade koika_acl2 to single-backend ACL2 (ablation); inductive (always) obligations are skipped")
    parser.add_argument("--dry-run", action="store_true",
                        help="Parse and validate only (no execution)")

    parser.add_argument("--refinement-contract", type=str, default=None,
                        help="Optional refinement-contract (state-map) JSON/YAML file to validate")
    parser.add_argument("--candidate-rtl", type=str, default=None,
                        help="Path to a Candidate RTL (.v) for RTL Conformance checking (Mode B)")
    parser.add_argument("--refinement-miter", action="store_true", default=False,
                        help="With --candidate-rtl: build and prove a state-equality refinement "
                             "miter (k-induction) instead of bounded trace conformance")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    return parser


def _extract_width(data_type: str) -> Optional[int]:
    """Return bit width from a type string like 'bits<8>' or 'signed<bits<16>>'."""
    if data_type == "bool":
        return 1
    if not isinstance(data_type, str):
        return None
    if data_type.startswith("bits<"):
        try:
            return int(data_type[5:-1])
        except ValueError:
            pass
    elif data_type.startswith("signed<bits<"):
        try:
            return int(data_type[12:-2])
        except ValueError:
            pass
    return None


def _mc_non_vacuity_errors(spec_module, prop: str, rtl_text: str) -> list:
    """Post-lowering non-vacuity checks for a model-checking obligation.

    - at least one rule body must survive the lowering (a design with rules
      that becomes a no-op is a vacuous PASS);
    - a property that references a memory state needs that memory to be
      present in the lowered design (declared signal name).
    """
    errors = []
    from isir.lowering.koika_to_rtl import get_last_lowered_rule_count

    if getattr(spec_module, "rule_ops", None) and get_last_lowered_rule_count() == 0:
        errors.append("no rule body survived lowering (vacuous design)")

    prop_op = next((p for p in getattr(spec_module, "property_ops", []) or []
                    if getattr(p, "prop_name", None) == prop), None)
    if prop_op is not None:
        text = str(getattr(prop_op, "expression", ""))
        mem_names = {s.state_name for s in getattr(spec_module, "state_ops", []) or []
                     if getattr(s, "kind", "") == "memory"}
        used = set(re.findall(r"mem_(?:read|write)\s+(\w+)", text)) & mem_names
        from isir.lowering.koika_to_rtl import _reg_ctor
        for mem in sorted(used):
            # Kōika lowers a memory to a register signal Reg_<Capitalized>.
            cands = (mem, _reg_ctor(mem))
            if not any(re.search(r"\b" + re.escape(c) + r"\b", rtl_text or "")
                       for c in cands):
                errors.append(
                    f"property references memory '{mem}' but the lowered design "
                    f"does not contain it")
    return errors


def _rtl_signal_map(spec_module) -> tuple:
    """Derive the ISIR → RTL signal-name mapping used by the SVA ``bind``.

    The Kōika/cuttlec backend renames signals from the ISIR names: registers
    (including internalized inputs/outputs) become the ``reg_t`` constructors
    ``Reg_<Capitalized>`` (see ``koika_to_rtl._reg_ctor``), and the reset
    becomes ``rst_n`` (active‑low).  Returns ``(signal_map, reset_inverted)``.
    """
    from isir.lowering.koika_to_rtl import _reg_ctor

    signal_map: Dict[str, str] = {}
    reset_inverted = False
    for s in getattr(spec_module, "state_ops", []):
        if getattr(s, "kind", "") == "register" and getattr(s, "state_name", ""):
            signal_map[s.state_name] = _reg_ctor(s.state_name)
    for inp in getattr(spec_module, "inputs", []):
        if getattr(inp, "name", ""):
            # Inputs are exposed as top-level `Inp_<name>` ports (injected by
            # the long-path post-processing), driven onto the internalized
            # register wires.
            signal_map[inp.name] = f"Inp_{inp.name}"
    for rst in getattr(spec_module, "resets", []):
        if isinstance(rst, dict) and rst.get("name"):
            rst_name = rst["name"]
            signal_map[rst_name] = rst_name if rst_name.endswith("_n") else f"{rst_name}_n"
            if rst.get("polarity") == "active_high":
                reset_inverted = True
    return signal_map, reset_inverted


def _drive_inputs(assert_mod, spec_module) -> None:
    """Add SVA ``assume`` constraints forcing each free input high, so the
    model checker explores the state transitions instead of leaving an
    input-gated rule dormant (which would make every invariant vacuously true).
    """
    from isir.dialects.asserts import AssertAssumeOp
    for inp in getattr(spec_module, "inputs", []):
        if getattr(inp, "name", ""):
            assert_mod.assumptions.append(
                AssertAssumeOp(condition=inp.name, label=f"drive_{inp.name}")
)


def _force_inputs_rtl_str(content: str, spec_module) -> str:
    """Return RTL with the free inputs forced high (string version)."""
    drivers = []
    for inp in getattr(spec_module, "inputs", []):
        name = getattr(inp, "name", "")
        if not name:
            continue
        w = _extract_width(inp.data_type) or 1
        rtl_name = f"Inp_{name}"
        content = re.sub(rf"input\s*(?:\[[^\]]*\]\s*)?{rtl_name}\s*,", "", content)
        drivers.append(f"  wire [{w-1}:0] {rtl_name} = {w}'b{'1' * w};")
    if drivers:
        m = re.search(r"\)\s*;", content)
        if m:
            content = content[:m.end()] + "\n" + "\n".join(drivers) + content[m.end():]
    return content


def _inject_inline_assertions_str(content: str, assert_mod, signal_widths,
                                  signal_map, reset_inverted: bool) -> str:
    """Return RTL with the inline SVA assertions appended (string version)."""
    inline_code = assert_to_sva_convert_inline(
        assert_mod,
        signal_widths=signal_widths,
        signal_map=signal_map,
        reset_inverted=reset_inverted
)
    idx = content.rfind("endmodule")
    if idx == -1:
        raise ValueError("No 'endmodule' found in RTL")
    return content[:idx] + inline_code + "\n" + content[idx:]


def _force_inputs_in_rtl(rtl_file: Path, spec_module) -> None:
    """Force the free inputs high in the generated RTL so the model checker
    explores the state transitions (an input-gated rule that never fires makes
    every invariant vacuously true).  The input ports are turned into driven
    constant wires inside the module, keeping the DUT as the top so the SVA
    ``bind`` still applies."""
    rtl_file.write_text(_force_inputs_rtl_str(rtl_file.read_text(), spec_module), encoding="utf-8")


def _inject_inline_assertions(rtl_file: Path, assert_mod, signal_widths,
                              signal_map, reset_inverted: bool) -> None:
    """Append inline SVA assertions inside the RTL module (before ``endmodule``).

    Yosys/SymbiYosys does not apply SystemVerilog ``bind``, so the assertions
    must live inside the design module itself, referencing the real RTL signal
    names."""
    content = _inject_inline_assertions_str(
        rtl_file.read_text(), assert_mod, signal_widths, signal_map, reset_inverted
)
    rtl_file.write_text(content, encoding="utf-8")


def _print_perf_stats(stats: PERFStats) -> None:
    """Pretty‑print PERF traversal statistics using the diagnostics module."""
    if stats is None:
        return
    print()
    # Use the new diagnostics module for a richer report.
    print_diagnostics(stats)
    print()


def _print_summary(report: VerificationReport, show_proof: bool = False) -> None:
    """Print a human‑readable verification summary, optionally including proof scripts."""
    passed = sum(1 for o in report.obligations if o.status == Status.PASS)
    skipped = sum(1 for o in report.obligations if o.status == Status.SKIPPED)
    gated = sum(1 for o in report.obligations if o.status == Status.SAT_GATED)
    cex_pruned = sum(1 for o in report.obligations
                     if o.status == Status.FAIL and o.error_message
                     and "counterexample" in o.error_message.lower())
    failed = len(report.obligations) - passed - skipped - gated
    parts = [f"{passed} passed", f"{failed} failed"]
    if gated:
        parts.append(f"{gated} sat-gated")
    if cex_pruned:
        parts.append(f"{cex_pruned} counterexample-pruned")
    if skipped:
        parts.append(f"{skipped} skipped")
    print(f"\n===== Verification Summary: {', '.join(parts)} =====\n")
    for obl in report.obligations:
        status_label = {Status.PASS: "PASS", Status.SKIPPED: "SKIPPED",
                        Status.SAT_GATED: "SAT-GATED"}.get(obl.status, "FAIL")
        print(f"{status_label}: {obl.property} ({obl.backend})")
        if obl.status not in (Status.PASS, Status.SKIPPED, Status.SAT_GATED) and obl.error_message:
            print(f"   Error: {obl.error_message[:200]}")
        if show_proof and obl.status == Status.PASS and obl.proof_script:
            print(f"   Proof:\n{obl.proof_script}")
    print(f"\n===== {'All properties hold' if failed == 0 else 'Some properties failed'} =====\n")


def _configured_mc_prover(config):
    """The configured mc prover (default config: ric3).  ``houdini`` is
    ISIR-level and is collapsed to ``ric3`` for this RTL-level path."""
    from isir.verification.model_checker import resolve_mc_prover
    p = resolve_mc_prover(config)
    return p if p in ("bmc", "induction", "abc_pdr", "ric3") else "ric3"


def verify_spec(args: argparse.Namespace) -> int:
    """Execute the verify command."""
    log_level = "DEBUG" if args.debug else "INFO"
    setup_logging(level=log_level)

    config = load_config()
    project_root = get_project_root()

    from isir.utils.config_loader import apply_houdini_cli_overrides
    apply_houdini_cli_overrides(config, args)
    try:
        from isir.utils.config_loader import format_houdini_config, houdini_config_hash
        for _line in format_houdini_config(config):
            logger.debug("%s", _line)
        logger.debug("houdini_config_hash=%s", houdini_config_hash(config))
    except Exception:
        pass

    if getattr(args, "no_cowork", False) and getattr(args, "acl2_only", False):
        logger.error("--no-cowork and --acl2-only are mutually exclusive")
        return 2

    if args.perf:
        config['proof']['perf']['enabled'] = True
        config['provers']['koika']['use_proof_library'] = False
        logger.info("PERF enabled via --perf flag")
    elif args.no_perf:
        config['proof']['perf']['enabled'] = False
        logger.info("PERF disabled via --no-perf flag")

    if getattr(args, "search", None):
        config.setdefault("proof", {})["search_strategy"] = args.search
        if args.search == "mcts":
            # Keep MCTS symmetric with the linear path: no proof-library head-start.
            config['provers']['koika']['use_proof_library'] = False
            logger.info("MCTS search: proof library disabled for symmetric baseline")
        logger.info("Search strategy set to '%s' via --search flag", args.search)

    perf_cfg = config.setdefault("proof", {}).setdefault("perf", {})
    if args.no_pareto:
        perf_cfg["scoring_tournament_size"] = 0
        logger.info("Ablation: Pareto pruning disabled")
    if args.no_trace_alignment:
        dims = perf_cfg.get("dimensions", [])
        if "trace_alignment" in dims:
            dims.remove("trace_alignment")
            perf_cfg["dimensions"] = dims
            logger.info("Ablation: trace_alignment dimension removed")
    if args.no_reflection:
        perf_cfg["use_reflection"] = False
        logger.info("Ablation: reflection feedback disabled")

    if getattr(args, "no_skeleton", False):
        config.setdefault("provers", {}).setdefault("koika", {}).setdefault("prove", {})["skeleton_enabled"] = False
        config.setdefault("proof", {}).setdefault("perf", {})["try_skeleton_first"] = False
        logger.info("Recursive proof skeleton disabled via --no-skeleton flag (linear + PERF skeleton-first)")

    if getattr(args, "no_coqc_fallback", False):
        config.setdefault("provers", {}).setdefault("koika", {}).setdefault("prove", {})["coqc_fallback"] = False
        logger.info("Deterministic coqc fallback disabled via --no-coqc-fallback flag (pure-LLM baseline)")

    if getattr(args, 'mc_lemmas', False):
        config.setdefault("provers", {}).setdefault("koika", {})["use_mc_lemmas"] = True
        logger.info("Ablation: MC lemma injection enabled")
    elif getattr(args, 'no_mc_lemmas', False):
        config.setdefault("provers", {}).setdefault("koika", {})["use_mc_lemmas"] = False
        logger.info("Ablation: MC lemma injection disabled")

    if getattr(args, 'mc_prover', None):
        config.setdefault("verification", {})["mc_prover"] = args.mc_prover
        logger.info("MC prover set to '%s' via --mc-prover", args.mc_prover)

    try:
        _validate_config(config)
    except ValueError as e:
        logger.error(f"Configuration validation failed: {e}")
        return 1

    if args.dry_run:
        logger.info("DRY RUN: Configuration and spec are valid.")
        input_path = Path(args.input).resolve()
        if not input_path.exists():
            logger.error(f"Input file not found: {input_path}")
            return 1
        try:
            validate_isir_file(input_path)
            ast_doc = parse_isir(input_path)
            if not hasattr(ast_doc, "module") or not ast_doc.module:
                logger.error("Parsed spec does not contain a module")
                return 1
            spec_module = convert_ast_to_isir_module(ast_doc.module)
            logger.info(f"Design: {spec_module.name}")
            logger.info(f"Obligations: {len(spec_module.proof_obligations)}")
            logger.info("Dry run completed successfully.")
            return 0
        except Exception as e:
            logger.error(f"Dry run failed: {e}")
            return 1

    input_path = Path(args.input).resolve()
    if not input_path.exists():
        logger.error(f"Input file not found: {input_path}")
        return 1

    try:
        validate_isir_file(input_path)
    except Exception as e:
        logger.error(f"Schema validation failed: {e}")
        return 1

    try:
        ast_doc = parse_isir(input_path)
    except Exception as e:
        logger.error(f"Parsing failed: {e}")
        return 1

    if not hasattr(ast_doc, "module") or not ast_doc.module:
        logger.error("Parsed spec does not contain a module")
        return 1

    try:
        spec_module = convert_ast_to_isir_module(ast_doc.module)
    except Exception as e:
        logger.error(f"AST → SpecModule conversion failed: {e}")
        return 1

    if config.get("verification", {}).get("split_monolithic_rules", False):
        logger.info("Applying rule‑splitting pass (split_monolithic_rules = true).")
        try:
            spec_module = split_rules(spec_module)
        except Exception as e:
            logger.error(f"Rule splitting failed: {e}")
            return 1

    # Write-conflict candidates (same section as compile): several rules
    # writing the same state in one cycle resolve last-writer-wins.
    from isir.utils.memory import memory_policy
    if memory_policy(spec_module) == "assume_initialized":
        logger.warning("memory_policy: assume_initialized — memory initial state is "
                       "assumed (not proved); memory-dependent claims must say so.")

    from isir.lowering.write_conflicts import write_conflicts, format_write_conflicts
    _conflicts = write_conflicts(spec_module)
    if _conflicts:
        print("Write-conflict candidates:")
        for _line in format_write_conflicts(_conflicts):
            print(_line)

    design_name = spec_module.name
    if args.out_dir:
        base_out = Path(args.out_dir).resolve()
    else:
        base_out = project_root / config.get("directories", {}).get("build", "build") / "verify"
    out_dir = base_out / design_name
    out_dir.mkdir(parents=True, exist_ok=True)

    # Optional refinement-contract validation (capability: refinement_contract).
    if getattr(args, "refinement_contract", None):
        from isir.verification.refinement_contract import (
            load_refinement_contract, validate_refinement_contract,
        )
        try:
            contract = load_refinement_contract(args.refinement_contract)
            errors = validate_refinement_contract(spec_module, contract)
        except Exception as e:  # noqa: BLE001
            logger.error("Refinement contract could not be loaded: %s", e)
            return 1
        print("capability: refinement_contract")
        print(f"refinement contract: {contract.name or args.refinement_contract}")
        print(f"status: {contract.status}")
        for err in errors:
            print(f"  error: {err}")
        if errors:
            return 1

    # Refinement miter (capability: refinement_contract): a formal state-equality
    # proof against the direct lowering, not a bounded trace sample.
    if getattr(args, "candidate_rtl", None) and getattr(args, "refinement_miter", False):
        from isir.verification.refinement_miter import prove_refinement
        _csm = None
        if getattr(args, "refinement_contract", None):
            from isir.verification.refinement_contract import load_refinement_contract
            try:
                _csm = load_refinement_contract(args.refinement_contract).signal_map or None
            except Exception:
                _csm = None
        try:
            mres = prove_refinement(spec_module, args.candidate_rtl, out_dir,
                                    engine="induction",
                                    candidate_state_names=_csm)
        except Exception as e:  # noqa: BLE001
            logger.error("Refinement miter failed: %s", e)
            return 1
        if args.output_format == "json":
            import json as _json
            print(_json.dumps(mres.to_dict(), indent=2))
        else:
            print("capability: refinement_contract")
            print(f"status: {mres.status}")
            print(f"compared: {', '.join(mres.compared)}")
            print(f"memory: {mres.memory_observation}")
            if mres.message:
                print(f"message: {mres.message}")
        return 0 if mres.status == "proved" else 1

    # RTL Conformance (Mode B): check an externally provided Candidate RTL.
    if getattr(args, "candidate_rtl", None):
        from isir.lowering.verify_candidate import verify_candidate_rtl
        try:
            result = verify_candidate_rtl(spec_module, args.candidate_rtl)
        except Exception as e:  # noqa: BLE001
            logger.error("Candidate RTL conformance check failed: %s", e)
            return 1
        if args.output_format == "json":
            import json as _json
            print(_json.dumps(result.to_dict(), indent=2))
        else:
            print(f"design: {result.design}")
            print(f"status: {result.status}")
            for rec in result.records:
                print(f"  divergent: {rec.primary_spec_item_id} (counterexample @ {rec.counterexample})")
            if result.message:
                print(f"message: {result.message}")
        return 0 if result.status != "error" else 1

    obligations = spec_module.proof_obligations
    if not obligations:
        logger.warning("No proof obligations found in the specification.")
        return 0

    # Filter obligations by backend if specified
    if args.backend:
        target_backend = _canonical_backend(args.backend)
        target_provers = set(_backend_provers(target_backend))
        filtered = []
        for po in obligations:
            engine = po.get("engine") if isinstance(po, dict) else getattr(po, "engine", "theorem_proving")
            if engine == "model_checking":
                # model_checking obligations are covered by any target whose
                # prover set includes mc.
                if "mc" in target_provers:
                    filtered.append(po)
            else:
                po_backend = po.get("backend") if isinstance(po, dict) else getattr(po, "backend", None)
                po_canon = _canonical_backend(po_backend)
                # A target covers an obligation when they share at least one
                # prover (a single backend proves its side of a co-work; a
                # co-work proves any single side, and a 3-way proves any subset).
                if po_canon and set(_backend_provers(po_canon)) & target_provers:
                    filtered.append(po)
        if not filtered:
            logger.warning(f"No proof obligations match backend '{args.backend}'.")
            print(f"SKIPPED: no proof obligations match backend '{args.backend}'.")
            return 0
        obligations = filtered

    theorem_obligations = []
    mc_obligations = []
    for po in obligations:
        engine = po.get("engine") if isinstance(po, dict) else getattr(po, "engine", "theorem_proving")
        if engine == "model_checking":
            mc_obligations.append(po)
        else:
            theorem_obligations.append(po)

    # Lemma-share: prove transition step-identities BEFORE always inductions so
    # the ACL2-proved lemmas are available to the induction.  Stable sort keeps
    # the original relative order within each kind.
    def _obligation_rank(po) -> int:
        prop = po.get("property") if isinstance(po, dict) else getattr(po, "property", "")
        kind = _property_kind(spec_module, prop)
        if kind == "transition":
            return 0
        if kind == "always":
            return 1
        return 2
    theorem_obligations = sorted(theorem_obligations, key=_obligation_rank)

    rtl_dir = None
    assertions_dir = None
    rtl_file = None
    assertions_file = None
    koika_needs_mc_prep = False

    use_mc_lemmas = config.get("provers", {}).get("koika", {}).get("use_mc_lemmas", False)
    if use_mc_lemmas:
        # Check if any theorem obligation uses the Koika backend (including the
        # co-work koika_acl2, whose `always` obligations are proved on the Koika
        # side and so can consume the MC-proved invariant lemmas).
        for po in theorem_obligations:
            backend = po.get("backend") if isinstance(po, dict) else getattr(po, "backend", "")
            canon = _canonical_backend(backend)
            # koika/koika_acl2 consume MC lemmas; the combined mc backends need
            # the koika-generated RTL for the MC prover.  The pure
            # model_checking engine has its own RTL path, so it is excluded.
            if canon in ("koika", "koika_acl2", "koika_mc", "acl2_mc",
                         "koika_acl2_mc"):
                koika_needs_mc_prep = True
                break

    if koika_needs_mc_prep:
        logger.info("Preparing RTL and SVA for MC lemma injection.")
        rtl_dir = out_dir / "mc_prep" / "rtl"
        assertions_dir = out_dir / "mc_prep" / "assertions"
        rtl_dir.mkdir(parents=True, exist_ok=True)
        assertions_dir.mkdir(parents=True, exist_ok=True)

        try:
            # Generate RTL via Koika
            rtl_container = koika_to_rtl_convert(spec_module, rtl_dir)
            rtl_file = rtl_dir / f"{design_name}.v"
            if not rtl_file.exists():
                nested = rtl_dir / f"{design_name}.v" / f"{design_name}.v"
                if nested.exists():
                    rtl_file = nested
                else:
                    # search
                    for candidate in sorted(rtl_dir.rglob("*.v")):
                        rtl_file = candidate
                        break
            if not rtl_file or not rtl_file.exists():
                logger.error("Could not locate generated Verilog file for MC prep.")
                koika_needs_mc_prep = False
        except Exception as e:
            logger.error("RTL generation for MC prep failed: %s", e)
            koika_needs_mc_prep = False

        if koika_needs_mc_prep and rtl_file and rtl_file.exists():
            try:
                # Generate SVA assertions
                assert_mod = isir_to_assert_convert(spec_module)
                _drive_inputs(assert_mod, spec_module)
                signal_widths: Dict[str, int] = {}
                for state_op in spec_module.state_ops:
                    w = _extract_width(state_op.data_type)
                    if w is not None:
                        signal_widths[state_op.state_name] = w
                for inp in spec_module.inputs:
                    w = _extract_width(inp.data_type)
                    if w is not None:
                        signal_widths[inp.name] = w
                for outp in spec_module.outputs:
                    w = _extract_width(outp.data_type)
                    if w is not None:
                        signal_widths[outp.name] = w
                signal_map, reset_inverted = _rtl_signal_map(spec_module)
                _inject_inline_assertions(rtl_file, assert_mod, signal_widths, signal_map, reset_inverted)
                _force_inputs_in_rtl(rtl_file, spec_module)
                assertions_file = None  # assertions are inline in the RTL
            except Exception as e:
                logger.error("Inline assertion injection for MC prep failed: %s", e)
                koika_needs_mc_prep = False
                assertions_file = None

    # Build context for proof skill
    context: Dict[str, Any] = {
        "spec_module": spec_module,
        "config": config,
    }
    if koika_needs_mc_prep and rtl_file:
        context["rtl_file_path"] = str(rtl_file)
        logger.info("Provided inline-asserted RTL path for automatic MC lemma injection.")

    results: List[ProofObligationResult] = []

    # P2 (cold-run closure): populate the MC-lemma evidence registry BEFORE the
    # theorem phase so the fast skeleton can `exact {prop}_mc` on a cold run.
    # The proof phase repeats this pre-run; both are idempotent.
    if theorem_obligations and config.get("provers", {}).get("koika", {}).get("use_mc_lemmas", False):
        try:
            from isir.verification.proof.proof_skill import prepare_model_check_lemmas
            prepare_model_check_lemmas(
                spec_module, config,
                rtl_file_path=str(rtl_file) if rtl_file and Path(rtl_file).exists() else None,
                assertions_file_path=str(assertions_file) if assertions_file else None,
            )
        except Exception as e:
            logger.warning("CLI-level MC pre-run failed (the proof phase will retry): %s", e)

    if theorem_obligations:
        backend_files: Dict[str, str] = {}
        backends_needed: set = set()

        for po in theorem_obligations:
            backend = po.get("backend") if isinstance(po, dict) else getattr(po, "backend", "koika")
            canonical = _canonical_backend(backend)
            downgrade_cowork = getattr(args, 'no_cowork', False) or _canonical_backend(args.backend) == "koika"
            acl2_only = getattr(args, 'acl2_only', False) or _canonical_backend(args.backend) == "acl2"
            canonical = _effective_backend(canonical, downgrade_cowork, acl2_only)
            for prover in _backend_provers(canonical):
                if prover in ("koika", "acl2"):
                    backends_needed.add(prover)   # mc needs no generated file

        if "koika" in backends_needed:
            coq_dir = out_dir / "coq"
            coq_dir.mkdir(exist_ok=True)
            coq_file = coq_dir / f"{design_name}.v"
            try:
                koika_mod = isir_to_koika_convert(spec_module)
                coq_code = "\n".join(koika_mod.state_definitions)
                coq_file.write_text(coq_code, encoding="utf-8")
                backend_files["koika"] = str(coq_file)
                logger.info(f"Coq/Kōika file written to {coq_file}")
            except Exception as e:
                logger.error(f"Failed to generate Coq file: {e}")
                return 1

        if "acl2" in backends_needed:
            acl2_dir = out_dir / "acl2"
            acl2_dir.mkdir(exist_ok=True)
            acl2_file = acl2_dir / f"{design_name}.lisp"
            try:
                acl2_mod = isir_to_acl2_convert(spec_module)
                acl2_code = acl2_mod.to_acl2_code() if hasattr(acl2_mod, "to_acl2_code") else _generate_acl2_from_module(acl2_mod)
                acl2_file.write_text(acl2_code, encoding="utf-8")
                backend_files["acl2"] = str(acl2_file)
                logger.info(f"ACL2 file written to {acl2_file}")
            except Exception as e:
                logger.error(f"Failed to generate ACL2 file: {e}")
                return 1

        try:
            if args.max_attempts is not None:
                # Propagate to the provers' LLM repair loops (Koika and ACL2),
                # which read config["proof"]["max_repair_attempts"] — the skill
                # attribute `max_repair_attempts` is never read.
                config.setdefault("proof", {})["max_repair_attempts"] = args.max_attempts
            proof_skill = LLMProofSkill(config=config)
            if args.no_llm:
                logger.warning("--no-llm flag is experimental; LLM may still be used for repair.")
        except Exception as e:
            logger.error(f"Failed to initialize proof skill: {e}")
            return 1

        # SAT gate pre-filter: short-circuit inductive (always) obligations whose
        # BASE_ENTAIL + IND_STEP pair is UNSAT (T3-certified induction).  The
        # gate is a pre-filter only; anything it does not resolve falls through
        # to the ITP below.
        sat_gate_results: Dict[str, Any] = {}
        if getattr(args, "sat_gate", False):
            from isir.verification.sat_gate.gate_runner import run_gate
            from isir.verification.sat_gate.policy import EvidenceAction
            try:
                _gate_rows, _gate_metrics = run_gate(spec_module)
                for _gr in _gate_rows:
                    sat_gate_results[_gr.property] = _gr
                _handled = _gate_metrics.handled_count()
                _cex = _gate_metrics.hard_actions.get("report_cex", 0)
                logger.info(
                    "SAT gate: %d branches, %d handled (%.1f%%): "
                    "%d sat-gated + %d counterexample-pruned (%d base, %d cti); "
                    "coverage %.2f",
                    _gate_metrics.eligible_pre, _handled,
                    _gate_metrics.resolution_rate() * 100,
                    _handled - _cex, _cex,
                    _gate_metrics.cex_base_count, _gate_metrics.cex_cti_count,
                    _gate_metrics.coverage(),
)
            except Exception as e:  # noqa: BLE001
                logger.warning("SAT gate pre-filter failed; falling through to the ITP: %s", e)

        # Lemma-share arm: transition step-identities proved by ACL2 are collected
        # here (as their Coq theorem names) and shared into later `always`
        # inductions, which may consume them via `Hint Resolve`.
        shared_step_lemmas: List[str] = []

        for po in theorem_obligations:
            prop_name = po.get("property") if isinstance(po, dict) else getattr(po, "property", "unknown")
            backend_raw = po.get("backend") if isinstance(po, dict) else getattr(po, "backend", "koika")
            canonical = _canonical_backend(backend_raw) or "koika"
            downgrade_cowork = getattr(args, 'no_cowork', False) or _canonical_backend(args.backend) == "koika"
            acl2_only = getattr(args, 'acl2_only', False) or _canonical_backend(args.backend) == "acl2"
            canonical = _effective_backend(canonical, downgrade_cowork, acl2_only)
            if getattr(args, "sat_gate", False) and prop_name in sat_gate_results:
                _gr = sat_gate_results[prop_name]
                if _gr.evidence_action is not None and _gr.evidence_action.value == "prove_step":
                    logger.info(
                        "SAT-gated '%s' (inductive pair UNSAT, T3): skipping ITP", prop_name,
)
                    results.append(ProofObligationResult(
                        property=prop_name,
                        status=Status.SAT_GATED,
                        backend="sat_gate",
                        error_message=None,
))
                    continue
                if _gr.evidence_action is not None and _gr.evidence_action.value == "report_cex":
                    logger.info(
                        "Counterexample found for '%s' (base entail SAT): skipping ITP", prop_name,
)
                    results.append(ProofObligationResult(
                        property=prop_name,
                        status=Status.FAIL,
                        backend="sat_gate",
                        error_message="counterexample found (REPORT_CEX)",
))
                    continue
            logger.info(f"Proving '{prop_name}' with backend {canonical}")

            start_time = time.time()
            po_context = dict(context)  # copy
            po_context["obligation"] = po

            cowork_result = None
            prop_kind = _property_kind(spec_module, prop_name)
            provers = _backend_provers(canonical)
            koika_ctx = None
            acl2_ctx = None
            prover_fns: Dict[str, Callable[[], ProofResult]] = {}

            if "koika" in provers:
                if "koika" not in backend_files:
                    logger.error("Coq file not generated; cannot prove.")
                    results.append(ProofObligationResult(
                        property=prop_name, status=Status.ERROR,
                        backend=canonical, error_message="Coq file missing"))
                    continue
                koika_ctx = dict(po_context)
                koika_ctx["coq_file_path"] = backend_files["koika"]
                koika_ctx["theorem_name"] = f"{prop_name}_proved"
                koika_ctx.pop("acl2_file_path", None)
                koika_ctx.pop("theorem_statement", None)
                if prop_kind == "always":
                    # Share the ACL2-proved transition step-identities into this
                    # induction so Koika can `Hint Resolve` them.
                    koika_ctx["shared_lemmas"] = list(shared_step_lemmas)
                def _koika_fn(ctx=koika_ctx):
                    return proof_skill.prove({**po, "backend": "koika"}, ctx)
                prover_fns["koika"] = _koika_fn

            if "acl2" in provers:
                if "acl2" not in backend_files:
                    logger.error("ACL2 file not generated; cannot prove.")
                    results.append(ProofObligationResult(
                        property=prop_name, status=Status.ERROR,
                        backend=canonical, error_message="ACL2 file missing"))
                    continue
                acl2_ctx = dict(po_context)
                acl2_ctx["acl2_file_path"] = backend_files["acl2"]
                acl2_ctx["theorem_name"] = f"{prop_name}_correct"
                acl2_ctx.pop("coq_file_path", None)
                acl2_ctx["theorem_statement"] = _extract_acl2_statement(acl2_mod, prop_name)
                def _acl2_fn(ctx=acl2_ctx):
                    if prop_kind == "always":
                        # ACL2 cannot prove induction; its half is wasted work.
                        return ProofResult(success=False,
                                           error_message="ACL2 cannot prove induction",
                                           backend="acl2")
                    if prop_kind == "transition":
                        # Step-identity: ACL2's :induct t skeleton closes it fast.
                        return proof_skill._prove_linear(
                            {**po, "backend": "acl2"}, ctx, "acl2")
                    return proof_skill.prove({**po, "backend": "acl2"}, ctx)
                prover_fns["acl2"] = _acl2_fn

            if "mc" in provers:
                mc_ctx = dict(po_context)
                def _mc_fn(ctx=mc_ctx):
                    if prop_kind != "always":
                        return ProofResult(success=False,
                                           error_message="MC inapplicable to non-invariant obligation",
                                           backend="mc")
                    return proof_skill.prove({**po, "engine": "model_checking"}, ctx)
                prover_fns["mc"] = _mc_fn

            # single-backend ACL2 on an `always` obligation: skip (cannot prove).
            if (len(prover_fns) == 1 and "acl2" in prover_fns
                    and prop_kind == "always"):
                logger.info(
                    "Skipping inductive obligation '%s' (kind=always): "
                    "ACL2 cannot prove induction", prop_name)
                results.append(ProofObligationResult(
                    property=prop_name, status=Status.SKIPPED, backend=canonical,
                    error_message="ACL2 cannot prove induction (skipped under single-backend ACL2)"))
                continue

            if len(prover_fns) == 1:
                cowork_result = next(iter(prover_fns.values()))()
            else:
                logger.info(
                    "Co-work (%s): dispatching %d provers concurrently for '%s'",
                    canonical, len(prover_fns), prop_name)
                from isir.verification.cowork import run_cowork_multi
                cw = run_cowork_multi(prover_fns, timeout=60)
                cowork_result = ProofResult(
                    success=cw.success, proof_script=cw.proof_script,
                    error_message=cw.error_message,
                    auxiliary_lemmas=cw.auxiliary_lemmas, metadata=cw.metadata,
                    duration=time.time() - start_time, backend=canonical)
                if not cw.success and koika_ctx is not None:
                    # All failed on the same sub-goal: reflect (LLM proposes a
                    # complete Coq script) then re-dispatch + re-prove.
                    from isir.verification.cowork import cowork_retry
                    retry = cowork_retry(
                        cw, proof_skill.llm,
                        lambda s: proof_skill._prove_linear(
                            {**po, "backend": "koika"}, koika_ctx, "koika",
                            initial_script=s))
                    if retry is not None:
                        retry.metadata["cross_backend_reflection"] = retry.proof_script or ""
                        cowork_result = retry
                        logger.info(
                            "Co-work reflection proved '%s' (no backend alone could)",
                            prop_name)

            # Lemma-share: a proved transition step-identity is a reusable
            # combinational lemma for later `always` inductions.
            if prop_kind == "transition" and cowork_result.success:
                shared_step_lemmas.append(f"{prop_name}_proved")
                logger.info(
                    "Shared step-identity '%s_proved' for later inductions",
                    prop_name)
            if cowork_result is not None:
                result = cowork_result
            else:
                try:
                    result: ProofResult = proof_skill.prove({**po, "backend": canonical}, po_context)
                except Exception as e:
                    logger.error(f"Proof attempt for '{prop_name}' failed with exception: {e}")
                    results.append(ProofObligationResult(
                        property=prop_name,
                        status=Status.ERROR,
                        backend=canonical,
                        error_message=str(e),
                        duration=time.time() - start_time
))
                    continue

            duration = time.time() - start_time
            status = Status.PASS if result.success else Status.FAIL
            proof_script = result.proof_script if (args.show_proof or args.debug) else None

            if result.success:
                logger.info(f"  PASS: {prop_name}")
                _safe_register_evidence(spec_module, prop_name, canonical, result)
            else:
                logger.error(f"  FAIL: {prop_name}: {result.error_message}")

            results.append(ProofObligationResult(
                property=prop_name,
                status=status,
                backend=canonical,
                iterations=result.iterations,
                proof_script=proof_script,
                error_message=result.error_message,
                duration=duration,
                details=result.metadata
))

        if args.perf_stats:
            stats = proof_skill.get_last_perf_stats()
            if stats and args.output_format != "json":
                _print_perf_stats(stats)

    if mc_obligations:
        sat_verdicts: Dict[str, Any] = {}
        driven_verdicts: Dict[str, Any] = {}
        input_mode = getattr(args, "mc_inputs", "free")
        # SMT route (Path B): full-design inductive checks via the SAT-gate
        # encoders, memories included.  Unresolved obligations fall back to the
        # sby route below; on sby-compatible designs the sby verdict is also
        # computed as the dual-encoder agreement check (both encoders run with
        # driven inputs, since that is the sby route's environment).
        if getattr(args, "mc_route", "sby") == "sat":
            from isir.verification.mc_smt import run_smt_mc
            from isir.lowering.rtl_differential import _long_path_skips
            sby_compatible = not _long_path_skips(spec_module)
            fallback = []
            for po in mc_obligations:
                prop = po.get("property") if isinstance(po, dict) else getattr(po, "property", "?")
                res = run_smt_mc(spec_module, prop, input_mode=input_mode)
                if res is None:
                    fallback.append(po)
                    continue
                logger.info("SMT MC: '%s' -> %s", prop, res.get("status"))
                # Transition properties have no SVA lowering (isir_to_assert
                # skips them), so the sby route can only return the
                # non-vacuity ERROR.  The SMT two-state transition check is
                # their supported route: accept it without a dual-encoder
                # cross-check (like a memory/arithmetic design).
                _is_transition = (
                    _property_kind(spec_module, prop) == "transition")
                if sby_compatible and not _is_transition:
                    # Keep the obligation for the sby loop: its verdict is the
                    # dual-encoder cross-check (results are merged afterwards).
                    sat_verdicts[prop] = res
                    driven_verdicts[prop] = (
                        res if input_mode == "driven"
                        else run_smt_mc(spec_module, prop, input_mode="driven")
                    )
                    fallback.append(po)
                    continue
                # Memory/arithmetic design: no sby cross-check is possible —
                # accept the sat verdict now and record the evidence.
                if res.get("status") == "proved":
                    logger.info(f"  PASS: {prop} (model checking, sat)")
                    _safe_register_mc_evidence(spec_module, prop, res)
                    results.append(ProofObligationResult(
                        property=prop, status=Status.PASS, backend="model_checking",
                        details=res.get("details"),
))
                else:
                    logger.error(f"  FAIL: {prop} (model checking, sat): {res.get('error')}")
                    _safe_register_mc_evidence(spec_module, prop, res)
                    results.append(ProofObligationResult(
                        property=prop, status=Status.FAIL, backend="model_checking",
                        error_message=res.get("error"),
))
            mc_obligations = fallback
            if not mc_obligations:
                return _finish_summary(results, args)

        sby_start_idx = len(results)
        logger.info(f"Running model checking for {len(mc_obligations)} obligation(s).")
        mc_dir = out_dir / "model_check"
        mc_dir.mkdir(exist_ok=True)

        # Use the already generated RTL/assertions if available, otherwise generate now
        if not rtl_file:
            rtl_dir = mc_dir / "rtl"
            rtl_dir.mkdir(exist_ok=True)
            try:
                rtl_container = koika_to_rtl_convert(spec_module, rtl_dir)
                rtl_file = rtl_dir / f"{design_name}.v"
                if not rtl_file.exists():
                    nested = rtl_dir / f"{design_name}.v" / f"{design_name}.v"
                    if nested.exists():
                        rtl_file = nested
                    else:
                        for candidate in sorted(rtl_dir.rglob("*.v")):
                            rtl_file = candidate
                            break
            except Exception as e:
                logger.error(f"RTL generation for model checking failed: {e}")
                for po in mc_obligations:
                    prop = po.get("property") if isinstance(po, dict) else getattr(po, "property", "?")
                    results.append(ProofObligationResult(
                        property=prop,
                        status=Status.ERROR,
                        backend="model_checking",
                        error_message=str(e)
))
                return _finish_summary(results, args)

        if not rtl_file or not rtl_file.exists():
            logger.error("Could not locate generated Verilog file for model checking.")
            for po in mc_obligations:
                prop = po.get("property") if isinstance(po, dict) else getattr(po, "property", "?")
                results.append(ProofObligationResult(
                    property=prop,
                    status=Status.ERROR,
                    backend="model_checking",
                    error_message="Verilog file not found"
))
            return _finish_summary(results, args)

        # The per-property flow writes each property's RTL into mc_dir/rtl.
        # Ensure the directory exists even when `rtl_file` was provided by the
        # MC-lemma prep path above (which skips the generation block).
        (mc_dir / "rtl").mkdir(parents=True, exist_ok=True)

        # Build the base assertion module + signal info once, then run the
        # model checker once per obligation so each property gets its own
        # PASS/FAIL verdict.
        assert_mod_full = isir_to_assert_convert(spec_module)
        _drive_inputs(assert_mod_full, spec_module)
        signal_widths: Dict[str, int] = {}
        for state_op in spec_module.state_ops:
            w = _extract_width(state_op.data_type)
            if w is not None:
                signal_widths[state_op.state_name] = w
        for inp in spec_module.inputs:
            w = _extract_width(inp.data_type)
            if w is not None:
                signal_widths[inp.name] = w
        for outp in spec_module.outputs:
            w = _extract_width(outp.data_type)
            if w is not None:
                signal_widths[outp.name] = w
        signal_map, reset_inverted = _rtl_signal_map(spec_module)
        base_rtl_content = rtl_file.read_text()

        for po in mc_obligations:
            prop = po.get("property") if isinstance(po, dict) else getattr(po, "property", "?")
            assert_mod = copy.copy(assert_mod_full)
            assert_mod.always_checks = [
                c for c in assert_mod_full.always_checks
                if getattr(c, 'label', None) == prop
            ]
            assert_mod.properties = [
                p for p in assert_mod_full.properties
                if getattr(p, 'label', None) == prop
            ]
            assert_mod.covers = [
                c for c in assert_mod_full.covers
                if getattr(c, 'label', None) == prop
            ]
            # Bounded liveness (`eventually`) is lowered to
            # `assert !(P && counter <= N)`, so a counterexample (disproved)
            # is the *witness* that P is reachable within N — the verdict is
            # inverted relative to a safety assertion.  Unbounded `cover`
            # directives are lowered to `assert !P` and invert the same way.
            is_liveness = any(
                getattr(p, 'kind', None) == 'eventually'
                for p in assert_mod.properties
            )
            is_cover = bool(assert_mod.covers)
            is_reachability = is_liveness or is_cover
            if is_reachability:
                # Reachability needs free inputs constrained only by the
                # environment `assume`s (e.g. legal_action).  The drive_*
                # heuristic that forces inputs high is a safety anti-vacuity
                # device and would over-constrain the environment (potentially
                # making it UNSAT), so drop it for liveness obligations.
                assert_mod.assumptions = [
                    a for a in assert_mod.assumptions
                    if not str(getattr(a, 'label', '')).startswith('drive_')
                ]
            if not assert_mod.always_checks and not assert_mod.properties and not assert_mod.covers:
                # Non-vacuity guard: nothing was lowered for this property, so
                # an "all properties hold" result would be vacuous.
                logger.error(f"No lowered assertion for '{prop}' — refusing a vacuous PASS.")
                results.append(ProofObligationResult(
                    property=prop,
                    status=Status.ERROR,
                    backend="model_checking",
                    error_message=f"no lowered assertion for property '{prop}' (vacuous)",
                    details={"code": "no_lowered_assertion", "vacuous": True},
))
                continue
            _vac = _mc_non_vacuity_errors(spec_module, prop, base_rtl_content)
            if _vac:
                logger.error(f"Non-vacuity guard failed for '{prop}': %s", "; ".join(_vac))
                from isir.lowering.rtl_differential import _long_path_skips as _lps
                results.append(ProofObligationResult(
                    property=prop,
                    status=Status.ERROR,
                    backend="model_checking",
                    error_message="; ".join(_vac),
                    details={"code": "non_vacuity_guard", "errors": _vac,
                             "rule_dropped": _lps(spec_module)},
))
                continue
            try:
                rtl_str = _inject_inline_assertions_str(
                    base_rtl_content, assert_mod, signal_widths, signal_map, reset_inverted
)
                # Reachability (liveness/cover) needs free inputs constrained
                # only by the environment `assume`s; forcing inputs high here
                # would over-constrain the environment (often to UNSAT).
                if not is_reachability:
                    rtl_str = _force_inputs_rtl_str(rtl_str, spec_module)
                prop_rtl = mc_dir / "rtl" / f"{design_name}_{prop}.v"
                prop_rtl.write_text(rtl_str, encoding="utf-8")
                mc_prover = _configured_mc_prover(config)
                if is_reachability:
                    # Reachability/liveness is a bounded search for a witness,
                    # so BMC is the natural engine — the configured IC3/PDR
                    # provers target safety invariants.  Allow a longer timeout
                    # than safety: the per-unrolling-step SMT solve grows
                    # super-linearly on large designs (e.g. cn04's unrolled
                    # 216-register array).
                    reach_timeout = config.get("verification", {}).get(
                        "reachability_timeout", 1800)
                    mc_result = run_model_check(
                        rtl_path=prop_rtl,
                        assertions_path=None,
                        top_module=design_name,
                        engine="bmc",
                        timeout=reach_timeout,
                    )
                elif mc_prover in ("abc_pdr", "ric3"):
                    mc_result = run_ic3_model_check(
                        rtl_path=prop_rtl,
                        top_module=design_name,
                        backend=mc_prover,
)
                else:
                    mc_result = run_model_check(
                        rtl_path=prop_rtl,
                        assertions_path=None,
                        top_module=design_name,
                        engine=mc_prover,
)
            except Exception as e:
                logger.error(f"Model checking failed for {prop}: {e}")
                results.append(ProofObligationResult(
                    property=prop,
                    status=Status.ERROR,
                    backend="model_checking",
                    error_message=str(e)
))
                continue

            if is_reachability:
                # Inverted verdict: a counterexample to the negated reachability
                # assertion is the witness that P IS reachable.
                mc_status = mc_result.get("status")
                if mc_status == "disproved":
                    logger.info(f"  PASS: {prop} (model checking; reachable)")
                    _safe_register_mc_evidence(spec_module, prop, mc_result)
                    results.append(ProofObligationResult(
                        property=prop,
                        status=Status.PASS,
                        backend="model_checking",
                        details={"engine": mc_result.get("details", {}).get("engine", "bmc"),
                                 "reachability": True},
                        duration=mc_result.get("duration")
))
                elif mc_status == "proved":
                    logger.error(f"  FAIL: {prop} (model checking; not reachable)")
                    results.append(ProofObligationResult(
                        property=prop,
                        status=Status.FAIL,
                        backend="model_checking",
                        error_message="goal not reachable",
                        duration=mc_result.get("duration")
))
                else:
                    logger.error(f"  ERROR: {prop} (model checking inconclusive): {mc_result.get('error')}")
                    results.append(ProofObligationResult(
                        property=prop,
                        status=Status.ERROR,
                        backend="model_checking",
                        error_message=mc_result.get("error"),
                        duration=mc_result.get("duration")
))
            elif mc_result.get("success"):
                # Non-vacuity guard: if the long-path lowering dropped rules or
                # ops, this PASS is for a REDUCED design — never report PASS.
                from isir.lowering.rtl_differential import _long_path_skips
                _dropped = _long_path_skips(spec_module)
                if _dropped:
                    _msg = ("reduced design: lowering dropped unsupported ops ("
                            + ", ".join(_dropped) + ") — model-check PASS is vacuous")
                    logger.error(f"  {prop}: {_msg}")
                    results.append(ProofObligationResult(
                        property=prop,
                        status=Status.ERROR,
                        backend="model_checking",
                        error_message=_msg,
                        details={"code": "reduced_lowering", "rule_dropped": _dropped},
))
                    continue
                logger.info(f"  PASS: {prop} (model checking)")
                _safe_register_mc_evidence(spec_module, prop, mc_result)
                results.append(ProofObligationResult(
                    property=prop,
                    status=Status.PASS,
                    backend="model_checking",
                    details={"engine": mc_result.get("details", {}).get("engine", "bmc")},
                    duration=mc_result.get("duration")
))
            else:
                logger.error(f"  FAIL: {prop} (model checking): {mc_result.get('error') or 'Counterexample found'}")
                results.append(ProofObligationResult(
                    property=prop,
                    status=Status.FAIL,
                    backend="model_checking",
                    error_message=mc_result.get("error"),
                    duration=mc_result.get("duration")
))

        # Dual-encoder agreement gate (sat route): the sby route always runs
        # with driven inputs, so the cross-check compares the DRIVEN sat
        # verdict against the sby result.  A concrete driven-mode disagreement
        # refuses both verdicts; otherwise the primary sat verdict (free
        # inputs by default — the sound environment) stands, since a
        # replay-verified free-input counterexample must never be hidden by an
        # input-forced sby PASS.
        if sat_verdicts:
            sby_by_prop = {
                r.property: r for r in results[sby_start_idx:]
                if getattr(r, "backend", "") == "model_checking"
            }
            for prop, sat_res in sat_verdicts.items():
                sby_res = sby_by_prop.get(prop)
                driven_res = driven_verdicts.get(prop)
                refuse = False
                if sby_res is not None and driven_res is not None:
                    driven_pass = driven_res.get("status") == "proved"
                    sby_pass = sby_res.status == Status.PASS
                    if driven_pass != sby_pass:
                        refuse = True
                        logger.error(
                            "Dual-encoder DISAGREEMENT on '%s': sat-driven=%s sby=%s — refusing both verdicts.",
                            prop, driven_res.get("status"), sby_res.status)
                if refuse and sby_res is not None:
                    for i, r in enumerate(results):
                        if r is sby_res:
                            results[i] = ProofObligationResult(
                                property=prop, status=Status.ERROR,
                                backend="model_checking",
                                error_message="dual-encoder disagreement (sat vs sby)")
                            break
                    continue
                # The primary sat verdict stands in place of the sby-appended
                # result (or is appended when sby never produced one).
                if sby_res is not None:
                    for i, r in enumerate(results):
                        if r is sby_res:
                            if sat_res.get("status") == "proved":
                                results[i] = ProofObligationResult(
                                    property=prop, status=Status.PASS,
                                    backend="model_checking",
                                    details=sat_res.get("details"))
                                _safe_register_mc_evidence(spec_module, prop, sat_res)
                            else:
                                results[i] = ProofObligationResult(
                                    property=prop, status=Status.FAIL,
                                    backend="model_checking",
                                    error_message=sat_res.get("error"))
                            break

    return _finish_summary(results, args)


def _finish_summary(results: List[ProofObligationResult], args: argparse.Namespace) -> int:
    """Print summary, optionally showing proofs, and save report if requested."""
    report = VerificationReport(
        design_name="",
        backend="",
        obligations=results,
)

    if hasattr(args, 'input'):
        report.design_name = Path(args.input).stem
    if args.backend:
        report.backend = _canonical_backend(args.backend) or "mixed"
    else:
        backends = set(o.backend for o in results)
        report.backend = ", ".join(sorted(backends)) if backends else "unknown"

    if args.output_format == "json":
        print(json.dumps(report.to_dict(), indent=2))
    else:
        _print_summary(report, show_proof=args.show_proof)

    if args.report:
        with open(args.report, "w") as f:
            json.dump(report.to_dict(), f, indent=2)
        logger.info(f"Report saved to {args.report}")

    all_passed = all(o.status in (Status.PASS, Status.SKIPPED, Status.SAT_GATED)
                     for o in results)
    return 0 if all_passed else 1


def _extract_acl2_statement(acl2_mod, prop_name: str) -> Optional[str]:
    """Try to retrieve the ACL2 formula for a given property name."""
    if acl2_mod is None:
        return None
    thm_name = f"{prop_name}_correct"
    for defthm in getattr(acl2_mod, "defthms", []):
        if defthm.thm_name == thm_name:
            return defthm.statement
    return None


def _safe_register_evidence(spec_module, prop_name: str, backend: str, result: ProofResult) -> None:
    """Register a successful theorem proof in the evidence database."""
    try:
        from isir.evidence.annotator import add_evidence_to_registry, create_evidence_ref
        evidence_type = "coq_theorem" if backend == "koika" else "acl2_theorem"
        ref_value = f"file://{result.proof_script}" if result.proof_script else f"local:{prop_name}"
        evidence = create_evidence_ref(
            evidence_type=evidence_type,
            ref_type="uri" if result.proof_script else "local_id",
            ref_value=ref_value,
            engine="theorem_proving",
            status="proved",
            property_name=prop_name
)
        add_evidence_to_registry(evidence, property_name=prop_name)
        logger.info(f"Evidence registered for {prop_name}")
    except Exception as e:
        logger.warning(f"Failed to register evidence: {e}")


def _safe_register_mc_evidence(spec_module, prop_name: str, mc_result: Dict[str, Any]) -> None:
    """Register model‑checking evidence (proved or counterexample)."""
    try:
        from isir.evidence.annotator import add_evidence_to_registry, create_evidence_ref
        if mc_result["status"] == "proved":
            ev_type = "inductive_invariant"
            status = "proved"
            ref_value = f"local:{prop_name}"
        else:
            ev_type = "counterexample_trace"
            status = "counterexample"
            ref_value = str(mc_result.get("counterexample_trace") or f"local:{prop_name}")
        evidence = create_evidence_ref(
            evidence_type=ev_type,
            ref_type="uri" if mc_result.get("counterexample_trace") else "local_id",
            ref_value=ref_value,
            engine="model_checking",
            status=status,
            property_name=prop_name
)
        # Fix A: carry the design name so design-filtered registry queries
        # (the MC-lemma injection and the `exact`-twin seeding) can find the
        # sat-route evidence on a fresh run.
        add_evidence_to_registry(
            evidence, property_name=prop_name,
            design_name=getattr(spec_module, "name", None))
        logger.info(f"Model‑checking evidence registered for {prop_name}")
    except Exception as e:
        logger.warning(f"Failed to register model‑checking evidence: {e}")


def _generate_acl2_from_module(acl2_mod) -> str:
    """Generate a simple ACL2 Lisp file from an ACL2Module."""
    parts = [f";; Generated from ISIR design {acl2_mod.name}"]
    for defun in acl2_mod.defuns:
        parts.append(str(defun))
    for defthm in acl2_mod.defthms:
        parts.append(str(defthm))
    return "\n".join(parts) + "\n"


def main() -> int:
    parser = _setup_arg_parser()
    args = parser.parse_args()
    return verify_spec(args)


if __name__ == "__main__":
    sys.exit(main())
