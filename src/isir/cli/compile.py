# src/isir/cli/compile.py
#
# CLI subcommand `compile` – parses a .isir file, lowers to the
# chosen backend, and generates output (RTL, Coq, ACL2, assertions).
# Uses the canonical AST-to-ISIR conversion and the consolidated
# synthesis pass (koika_to_rtl) for RTL generation.
# Optionally runs Verilator simulation after RTL generation.
# If enabled in config, automatically splits monolithic ite‑rules
# before lowering (see `split_monolithic_rules` in config.yaml).

import argparse
import json
import sys
import time
import shutil
from pathlib import Path
from typing import Optional, Dict, List
from isir.parser.parser import parse_isir
from isir.parser.validator import validate_isir_file
from isir.lowering.ast_to_isir import convert_ast_to_isir_module
from isir.lowering.split_rules import split_rules
from isir.utils.logger import setup_logging, get_logger
from isir.utils.config_loader import load_config, get_project_root
from isir.utils.result_types import CompilationReport, BackendResult

logger = get_logger(__name__)


def _setup_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="isir compile",
        description="Compile a ISIR specification to various backends."
)
    parser.add_argument("input", type=str, help="Path to the .isir file")
    parser.add_argument("--out-dir", "-o", type=str, default=None,
                        help="Output directory (default: build/<design_name>/ under project root)")
    parser.add_argument("--backend", "-b", choices=["direct", "koika", "kalyx", "acl2", "assert", "diff", "diff3"], default="direct",
                        help="Target backend: direct (short-path RTL, default), koika (long-path RTL), kalyx (Kōika→Calyx→Verilog via the verified Kalyx compiler), "
                             "acl2, assert, diff (short-vs-long differential)")
    parser.add_argument("--assert-lang", choices=["sva", "vhdl", "verilog_ovl"], default="sva",
                        help="When backend=assert, choose assertion language (default: sva)")
    parser.add_argument("--no-rtl", action="store_true",
                        help="Skip RTL generation (only produce Coq/ACL2/assert files)")
    parser.add_argument("--rtl-direct", action="store_true",
                        help="Also emit the independent ISIR→RTL direct-lowering path (differential/replay reference)")
    parser.add_argument("--simulate", action="store_true",
                        help="After RTL generation, run Verilator simulation and produce a VCD trace")
    parser.add_argument("--cycles", type=int, default=None,
                        help="Number of cycles for simulation/differential (default from config)")
    parser.add_argument("--seed", type=int, default=0,
                        help="Random seed for differential simulation (default: 0)")
    parser.add_argument("--verilator-path", type=str, default=None,
                        help="Path to verilator executable (auto‑detected if omitted)")
    parser.add_argument("--koika-path", type=str, default=None,
                        help="Path to the Kōika compiler executable (default from config or PATH)")
    parser.add_argument("--output-format", choices=["json", "text"], default="text",
                        help="Output format: json for structured data, text for human-readable summary (default: text)")
    parser.add_argument("--refine", action="store_true",
                        help="Run the lowering-refinement check and gate on divergence")
    parser.add_argument("--strict-write-conflicts", action="store_true",
                        help="Treat write-conflict candidates (multiple rules writing the same "
                             "state in one cycle) as an error")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    return parser


def _extract_width(data_type: str) -> Optional[int]:
    """Return bit width from a type string like 'bits<8>'."""
    if data_type == "bool":
        return 1
    if data_type.startswith("bits<"):
        try:
            return int(data_type[5:-1])
        except ValueError:
            pass
    return None


def _timed_backend_compile(backend_name: str, func, *args, **kwargs) -> BackendResult:
    """Execute a compilation function, capturing result, duration and errors."""
    start = time.time()
    try:
        result = func(*args, **kwargs)
        success = result == 0
        duration = time.time() - start
        return BackendResult(
            backend=backend_name,
            success=success,
            duration=duration,
            error_message=None if success else "Compilation failed (see logs)"
)
    except Exception as e:
        duration = time.time() - start
        logger.error("Backend %s compilation error: %s", backend_name, e)
        return BackendResult(
            backend=backend_name,
            success=False,
            duration=duration,
            error_message=str(e)
)


def compile_spec(args: argparse.Namespace) -> int:
    """Execute the compile command."""
    log_level = "DEBUG" if args.debug else "INFO"
    setup_logging(level=log_level)

    config = load_config()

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

    design_name = spec_module.name
    if args.out_dir:
        base_out = Path(args.out_dir).resolve()
    else:
        base_out = get_project_root() / config.get("directories", {}).get("build", "build")
    out_dir = base_out / design_name
    out_dir.mkdir(parents=True, exist_ok=True)

    # Write-conflict candidates: several rules writing the same state in one
    # cycle are resolved last-writer-wins; surface the overlap early.
    from isir.lowering.write_conflicts import write_conflicts, format_write_conflicts
    _conflicts = write_conflicts(spec_module)
    if _conflicts:
        print("Write-conflict candidates:")
        for _line in format_write_conflicts(_conflicts):
            print(_line)
        if getattr(args, "strict_write_conflicts", False):
            logger.error("Write-conflict candidates found and --strict-write-conflicts is set.")
            return 1

    report = CompilationReport(
        design_name=design_name,
        input_file=str(input_path)
)

    logger.info(f"Compiling '{design_name}' → {args.backend} (output: {out_dir})")

    try:
        if args.backend == "direct":
            results = _compile_direct(spec_module, out_dir, args)
        elif args.backend == "koika":
            results = _compile_koika(spec_module, out_dir, args, config)
        elif args.backend == "kalyx":
            results = _compile_kalyx(spec_module, out_dir, args)
        elif args.backend == "acl2":
            results = _compile_acl2(spec_module, out_dir, args)
        elif args.backend == "assert":
            results = _compile_assert(spec_module, out_dir, args)
        elif args.backend == "diff":
            return _run_differential(spec_module, out_dir, args)
        elif args.backend == "diff3":
            return _run_differential3(spec_module, out_dir, args)
        else:
            logger.error(f"Unsupported backend: {args.backend}")
            return 1

        report.results.extend(results)

        if getattr(args, "refine", False):
            _run_refinement_gate(spec_module, out_dir, report)

        if args.simulate and args.backend == "koika" and not args.no_rtl:
            _run_simulation(spec_module, out_dir, args, config)

        if args.output_format == "json":
            print(json.dumps(report.to_dict(), indent=2))
        else:
            _print_human_readable(report)

        return 0 if report.overall_success() else 1

    except NotImplementedError as e:
        logger.error(f"Backend '{args.backend}' not fully implemented: {e}")
        return 1
    except Exception as e:
        logger.error(f"Compilation failed: {e}")
        logger.debug("Traceback:", exc_info=True)
        return 1


def _run_simulation(spec_module, out_dir, args, config) -> int:
    """Run Verilator simulation after successful Kōika compilation."""
    from isir.verification.simulation import simulate_design, SimulationError

    sim_dir = out_dir / "sim"
    sim_dir.mkdir(parents=True, exist_ok=True)

    logger.info(f"Running Verilator simulation for '{spec_module.name}'...")
    try:
        vcd_file = simulate_design(
            spec_module=spec_module,
            output_dir=sim_dir,
            cycles=args.cycles,
            config=config,
            verilator_path=args.verilator_path,
            koika_path=args.koika_path
)
        logger.info(f"Simulation complete. VCD: {vcd_file}")
        logger.info(f"Next: isir lift {vcd_file} --mapping {out_dir / 'rtl' / 'mapping.json'}")
        return 0
    except SimulationError as e:
        logger.error(f"Simulation failed: {e}")
        return 1


def _compile_koika(spec_module, out_dir, args, config) -> List[BackendResult]:
    """Compile to Kōika/Coq (verification model) and optionally RTL (synthesis)."""
    from isir.lowering.isir_to_koika import convert as isir_to_koika_convert
    from isir.lowering.koika_to_rtl import convert as koika_rtl_convert

    results = []

    logger.info("Lowering spec → Kōika verification model...")
    start = time.time()
    try:
        koika_mod = isir_to_koika_convert(spec_module)
        coq_dir = out_dir / "coq"
        coq_dir.mkdir(exist_ok=True)
        coq_file = coq_dir / f"{spec_module.name}.v"
        coq_code = koika_mod.to_coq_code() if hasattr(koika_mod, 'to_coq_code') else _generate_coq_from_module(koika_mod)
        coq_file.write_text(coq_code, encoding="utf-8")
        logger.info(f"Coq/Kōika verification file written to {coq_file}")
        results.append(BackendResult(
            backend="koika",
            success=True,
            duration=time.time() - start,
            output_file=str(coq_file)
))
    except Exception as e:
        logger.error(f"Failed to write Coq file: {e}")
        results.append(BackendResult(
            backend="koika",
            success=False,
            duration=time.time() - start,
            error_message=str(e)
))
        return results  # No RTL if Coq failed

    if not args.no_rtl:
        logger.info("Lowering ISIR → RTL (Kōika synthesis)...")
        start = time.time()
        rtl_dir = out_dir / "rtl"
        rtl_dir.mkdir(exist_ok=True)
        try:
            rtl_container = koika_rtl_convert(
                spec_module,
                rtl_dir,
                koika_path=args.koika_path,
)
            results.append(BackendResult(
                backend="rtl",
                success=True,
                duration=time.time() - start,
                output_file=str(rtl_dir / f"{spec_module.name}.v")
))
        except Exception as e:
            logger.error(f"RTL generation failed: {e}")
            results.append(BackendResult(
                backend="rtl",
                success=False,
                duration=time.time() - start,
                error_message=str(e)
))

    if getattr(args, "rtl_direct", False):
        logger.info("Lowering ISIR → RTL (direct path, independent)...")
        start = time.time()
        from isir.lowering.isir_to_rtl_direct import emit as direct_emit
        direct_dir = out_dir / "rtl_direct"
        try:
            rtl_path, mapping_path = direct_emit(spec_module, direct_dir, policy="sim")
            results.append(BackendResult(
                backend="rtl_direct",
                success=True,
                duration=time.time() - start,
                output_file=str(rtl_path)
))
            results.append(BackendResult(
                backend="rtl_direct_mapping",
                success=True,
                duration=time.time() - start,
                output_file=str(mapping_path)
))
        except Exception as e:
            logger.error(f"Direct RTL generation failed: {e}")
            results.append(BackendResult(
                backend="rtl_direct",
                success=False,
                duration=time.time() - start,
                error_message=str(e)
))

    return results


def _calyx_binary():
    """Locate the Calyx compiler: PATH, cargo's bin dir, or third_party/bin."""
    cand = shutil.which("calyx")
    if cand:
        return cand
    for p in (Path.home() / ".cargo" / "bin" / "calyx",
              Path(__file__).resolve().parents[3] / "third_party" / "bin" / "calyx"):
        if p.exists():
            return str(p)
    return None


def _kalyx_binary(root: Path):
    """Locate the kalyx emitter: the installer's link, else the build tree."""
    for cand in (root / "third_party" / "bin" / "kalyx",
                 root / "third_party" / "kalyx" / "_build" / "default"
                 / "src" / "ocaml" / "bin" / "kalyx_main.exe"):
        if cand.exists():
            return cand
    return None


def _compile_kalyx(spec_module, out_dir, args) -> List[BackendResult]:
    """Kōika → Calyx via the verified Kalyx compiler (third path).

    Fail-closed: designs outside kalyx's supported subset, or a missing
    kalyx build, skip with a clear status instead of emitting wrong RTL.
    """
    from isir.lowering.isir_to_kalyx import generate, kalyx_supported
    design_name = getattr(spec_module, "name", "design")
    reason = kalyx_supported(spec_module)
    if reason is not None:
        logger.warning("Kalyx backend skipped: %s", reason)
        return [BackendResult(backend="kalyx", success=False,
                              error_message=f"unsupported: {reason}",
                              metadata={"design_name": design_name, "skipped": True})]
    root = Path(__file__).resolve().parents[3]
    kalyx_bin = _kalyx_binary(root)
    if kalyx_bin is None:
        logger.warning("Kalyx binary not found (run install.sh); skipping.")
        return [BackendResult(backend="kalyx", success=False,
                              error_message="kalyx not installed",
                              metadata={"design_name": design_name, "skipped": True})]
    out_dir.mkdir(parents=True, exist_ok=True)
    design_v = out_dir / f"{design_name}.kalyx.v"
    design_v.write_text(generate(spec_module), encoding="utf-8")
    import subprocess
    try:
        proc = subprocess.run(
            ["bash", "-c",
             f'eval "$(opam env 2>/dev/null)"; "{kalyx_bin}" --file "{design_v}"'],
            capture_output=True, text=True, timeout=900)
    except Exception as e:
        return [BackendResult(backend="kalyx", success=False, error_message=str(e),
                              metadata={"design_name": design_name})]
    if proc.returncode != 0:
        return [BackendResult(
            backend="kalyx", success=False,
            error_message=(proc.stderr or proc.stdout or "failed")[-400:],
            output_file=str(design_v), metadata={"design_name": design_name})]
    futil = out_dir / f"{design_name}.futil"
    futil.write_text(proc.stdout, encoding="utf-8")
    output_file = str(futil)
    calyx = _calyx_binary()
    if calyx:
        import subprocess as _sp
        r = _sp.run([calyx, "-b", "verilog", str(futil)],
                    capture_output=True, text=True, timeout=300)
        if r.returncode == 0:
            output_file = str(out_dir / f"{design_name}_kalyx.v")
            Path(output_file).write_text(r.stdout, encoding="utf-8")
        else:
            logger.warning("calyx → Verilog failed: %s", (r.stderr or "")[-200:])
    return [BackendResult(backend="kalyx", success=True,
                          output_file=output_file,
                          metadata={"design_name": design_name, "futil": str(futil)})]


def _compile_direct(spec_module, out_dir, args) -> List[BackendResult]:
    """Short path: independent ISIR→RTL direct lowering (no Coq/Kōika toolchain)."""
    from isir.lowering.isir_to_rtl_direct import emit as direct_emit

    results = []
    logger.info("Lowering ISIR → RTL (direct path)...")
    start = time.time()
    direct_dir = out_dir / "rtl_direct"
    direct_dir.mkdir(parents=True, exist_ok=True)
    try:
        rtl_path, mapping_path = direct_emit(spec_module, direct_dir, policy="sim")
        results.append(BackendResult(
            backend="direct",
            success=True,
            duration=time.time() - start,
            output_file=str(rtl_path)
))
        results.append(BackendResult(
            backend="direct_mapping",
            success=True,
            duration=time.time() - start,
            output_file=str(mapping_path)
))
    except Exception as e:
        logger.error(f"Direct RTL generation failed: {e}")
        results.append(BackendResult(
            backend="direct",
            success=False,
            duration=time.time() - start,
            error_message=str(e)
))
    return results


def _run_differential(spec_module, out_dir, args) -> int:
    """Short-vs-long differential: generate both RTL models and compare lockstep."""
    from isir.lowering.rtl_differential import diff_design

    design = spec_module.name
    cycles = args.cycles or 8
    short_dir = out_dir / "rtl_direct"
    long_dir = out_dir / "rtl"
    logger.info(f"Running short-path vs long-path differential for '{design}' "
                f"(cycles={cycles}, seed={args.seed})...")

    try:
        result = diff_design(spec_module, short_dir, long_dir, cycles=cycles, seed=args.seed)
    except Exception as e:
        logger.error(f"Differential failed: {e}")
        return 1

    if args.output_format == "json":
        print(json.dumps({
            "capability": "lowering_differential",
            "design": design,
            "status": result.status,
            "observable": result.observable,
            "short_value": result.short_value,
            "long_value": result.long_value,
            "message": result.message,
            "memory_observation": getattr(result, "memory_observation", "none"),
        }, indent=2))
    else:
        print(f"{design}: {result.status}"
              + (f" ({result.observable}: short={result.short_value} long={result.long_value})"
                 if result.observable else "")
              + (f" — {result.message}" if result.message else "")
              + (f" [memory={getattr(result, 'memory_observation', 'none')}]"
                 if getattr(result, "memory_observation", "none") != "none" else ""))

    # `agreed_long_short` and `long_path_unsupported` are both non-failing outcomes;
    # a genuine divergence or an error is a failure.
    if result.status in ("agreed_long_short", "long_path_unsupported"):
        return 0
    return 1


def _run_differential3(spec_module, out_dir, args) -> int:
    """Three-path differential: direct == koika AND direct == kalyx."""
    from isir.lowering.rtl_differential import diff_design_three

    design = spec_module.name
    cycles = args.cycles or 8
    short_dir = out_dir / "rtl_direct"
    long_dir = out_dir / "rtl"
    kalyx_dir = out_dir / "rtl_kalyx"
    logger.info(f"Running three-path differential for '{design}' "
                f"(cycles={cycles}, seed={args.seed})...")
    try:
        result = diff_design_three(spec_module, short_dir, long_dir, kalyx_dir,
                                   cycles=cycles, seed=args.seed)
    except Exception as e:
        logger.error(f"Three-path differential failed: {e}")
        return 1
    if args.output_format == "json":
        print(json.dumps({
            "design": design, "status": result.status,
            "observable": result.observable,
            "short_value": result.short_value, "long_value": result.long_value,
            "message": result.message,
        }, indent=2))
    else:
        print(f"{design}: {result.status}"
              + (f" ({result.observable}: short={result.short_value} kalyx={result.long_value})"
                 if result.observable else "")
              + (f" \u2014 {result.message}" if result.message else ""))
    if result.status in ("agreed_three_paths", "kalyx_unsupported",
                         "kalyx_no_verilog", "long_path_unsupported"):
        return 0
    return 1


def _run_refinement_gate(spec_module, out_dir, report: CompilationReport) -> None:
    from isir.verification.lowering_refinement import (
        LoweringRefinementStatus, run_lowering_refinement,
)
    from isir.evidence.registry import EvidenceRegistry

    logger.info("Running lowering-refinement check...")
    start = time.time()
    registry = EvidenceRegistry()
    cache_dir = out_dir / "refinement_cache"
    try:
        ref_report = run_lowering_refinement(spec_module, cache_dir=cache_dir, registry=registry)
    except Exception as e:
        logger.error("Lowering-refinement check failed: %s", e)
        report.results.append(BackendResult(
            backend="refinement",
            success=False,
            duration=time.time() - start,
            error_message=str(e),
))
        return

    duration = time.time() - start
    n_fail = sum(1 for i in ref_report.items if i.status == LoweringRefinementStatus.BOUNDED_FAIL)
    n_pass = sum(1 for i in ref_report.items if i.status in (
        LoweringRefinementStatus.BOUNDED_PASS, LoweringRefinementStatus.PROOF_PASS))
    n_skip = sum(1 for i in ref_report.items if i.status == LoweringRefinementStatus.PROOF_OUT_OF_SCOPE)

    from isir.verification.attribution import attribute_report
    try:
        ar = attribute_report(ref_report, spec_module)
        report_file = out_dir / "refinement_attribution.json"
        import json as _json
        report_file.write_text(_json.dumps(ar.to_dict(), indent=2), encoding="utf-8")
        by_cat = ar.to_dict()["summary"]
    except Exception as e:
        logger.warning("Attribution failed: %s", e)
        by_cat = {}

    blocked = n_fail > 0
    logger.info("Refinement: %d pass, %d fail, %d out-of-scope (attribution %s).",
                n_pass, n_fail, n_skip, by_cat)
    report.results.append(BackendResult(
        backend="refinement",
        success=not blocked,
        duration=duration,
        metadata={"bounded_pass": n_pass, "bounded_fail": n_fail,
                  "proof_out_of_scope": n_skip, "blocked": blocked,
                  "attribution": by_cat},
))
    if blocked:
        logger.error("Lowering refinement found %d bounded_fail item(s); blocking pipeline.", n_fail)


def _compile_acl2(spec_module, out_dir, args) -> List[BackendResult]:
    from isir.lowering.isir_to_acl2 import convert as isir_to_acl2_convert

    logger.info("Lowering spec → acl2...")
    start = time.time()
    try:
        acl2_mod = isir_to_acl2_convert(spec_module)
        acl2_dir = out_dir / "acl2"
        acl2_dir.mkdir(exist_ok=True)
        acl2_file = acl2_dir / f"{spec_module.name}.lisp"
        acl2_code = acl2_mod.to_acl2_code() if hasattr(acl2_mod, 'to_acl2_code') else _generate_acl2_from_module(acl2_mod)
        acl2_file.write_text(acl2_code, encoding="utf-8")
        logger.info(f"ACL2 file written to {acl2_file}")
        return [BackendResult(
            backend="acl2",
            success=True,
            duration=time.time() - start,
            output_file=str(acl2_file)
)]
    except Exception as e:
        logger.error(f"Failed to write ACL2 file: {e}")
        return [BackendResult(
            backend="acl2",
            success=False,
            duration=time.time() - start,
            error_message=str(e)
)]


def _compile_assert(spec_module, out_dir, args) -> List[BackendResult]:
    """Compile to unified assert dialect, then lower to target assertion language."""
    from isir.lowering.isir_to_assert import convert as isir_to_assert_convert
    from isir.lowering.assert_to_sva import convert as assert_to_sva_convert
    from isir.lowering.assert_to_vhdl import convert as assert_to_vhdl_convert
    from isir.lowering.assert_to_verilog_ovl import convert as assert_to_verilog_ovl_convert

    logger.info("Lowering spec → assert...")
    start = time.time()
    try:
        assert_mod = isir_to_assert_convert(spec_module)
    except Exception as e:
        logger.error(f"Failed to lower to assert: {e}")
        return [BackendResult(
            backend=args.assert_lang,
            success=False,
            duration=time.time() - start,
            error_message=str(e)
)]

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

    if args.assert_lang == "sva":
        converter = assert_to_sva_convert
        suffix = ".sv"
        gen_func = lambda: converter(assert_mod, signal_widths=signal_widths, bind_to=spec_module.name)
    elif args.assert_lang == "vhdl":
        converter = assert_to_vhdl_convert
        suffix = ".vhd"
        gen_func = lambda: converter(assert_mod)
    elif args.assert_lang == "verilog_ovl":
        converter = assert_to_verilog_ovl_convert
        suffix = ".v"
        gen_func = lambda: converter(assert_mod)
    else:
        logger.error(f"Unsupported assertion language: {args.assert_lang}")
        return [BackendResult(backend=args.assert_lang, success=False, duration=0, error_message="Unsupported language")]

    start_gen = time.time()
    try:
        output_code = gen_func()
        assert_dir = out_dir / "assertions"
        assert_dir.mkdir(exist_ok=True)
        out_file = assert_dir / f"{spec_module.name}{suffix}"
        out_file.write_text(output_code, encoding="utf-8")
        logger.info(f"Assertions written to {out_file}")

        # Also emit an inline assertion fragment (no module wrapper / bind) for
        # SymbiYosys, which does not support SystemVerilog `bind`. The fragment
        # is meant to be appended inside the generated RTL.
        inline_file = None
        if args.assert_lang == "sva":
            from isir.lowering.assert_to_sva import convert_inline
            inline_code = convert_inline(assert_mod, signal_widths=signal_widths)
            inline_file = assert_dir / f"{spec_module.name}_inline{suffix}"
            inline_file.write_text(inline_code, encoding="utf-8")
            logger.info(f"Inline assertions written to {inline_file}")

        return [BackendResult(
            backend=args.assert_lang,
            success=True,
            duration=time.time() - start_gen,
            output_file=str(out_file),
            metadata={"inline_file": str(inline_file)} if inline_file else {}
)]
    except Exception as e:
        logger.error(f"Assertion generation failed: {e}")
        return [BackendResult(
            backend=args.assert_lang,
            success=False,
            duration=time.time() - start_gen,
            error_message=str(e)
)]


def _generate_coq_from_module(koika_mod) -> str:
    """Generate a simple Coq file from a KoikaModule."""
    lines = [f"(* Generated from ISIR design {koika_mod.name} *)", "Require Import Koika.", ""]
    for state_def in koika_mod.state_definitions:
        lines.append(state_def)
    for rule in koika_mod.rule_ops:
        if hasattr(rule, 'coq_definition'):
            lines.append(rule.coq_definition)
        else:
            lines.append(f"Definition {rule.rule_name} : rule := {{ ... }}.   (* placeholder *)")
    if koika_mod.design_op:
        lines.append(f"Definition {koika_mod.design_op.design_name} : design := ... .")
    for thm in koika_mod.theorem_ops:
        lines.append(f"Theorem {thm.theorem_name} : {thm.statement}.")
        lines.append("Proof. Admitted.")
        lines.append("")
    return "\n".join(lines) + "\n"


def _generate_acl2_from_module(acl2_mod) -> str:
    """Generate a simple ACL2 Lisp file from an ACL2Module."""
    parts = [f";; Generated from ISIR design {acl2_mod.name}"]
    for defun in acl2_mod.defuns:
        parts.append(str(defun))
    for defthm in acl2_mod.defthms:
        parts.append(str(defthm))
    return "\n".join(parts) + "\n"


def _print_human_readable(report: CompilationReport) -> None:
    """Print a human‑readable compilation summary (original style)."""
    print(f"""
┌──────────────────────────────────────────┐
│  ISIR Compilation Summary              │
├──────────────────────────────────────────┤
│  Design:     {report.design_name:<28} │
│  Input:      {report.input_file:<28} │
├──────────────────────────────────────────┤
│  Generated files / status:               │""")
    for res in report.results:
        status = "✓" if res.success else "✗"
        print(f"│    {status} {res.backend:<10} {res.output_file or res.error_message or 'N/A'}")
    print(f"└──────────────────────────────────────────┘")
    print()


def main() -> int:
    parser = _setup_arg_parser()
    args = parser.parse_args()
    return compile_spec(args)


if __name__ == "__main__":
    sys.exit(main())
