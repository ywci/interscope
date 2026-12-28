# src/isir/cli/validate_config.py
#
# CLI subcommand `validate-config` – validates the InterScope configuration
# file (conf/config.yaml) and checks for common conflicts, especially
# the PERF vs. use_proof_library conflict.

import yaml
import argparse
import sys
from pathlib import Path
from isir.utils.logger import setup_logging, get_logger
from isir.utils.config_loader import get_project_root, load_config

logger = get_logger(__name__)

if sys.stdout.isatty():
    RED = "\033[31m"
    YELLOW = "\033[33m"
    RESET = "\033[0m"
else:
    RED = ""
    YELLOW = ""
    RESET = ""


def _setup_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="isir validate-config",
        description="Validate the InterScope configuration file (conf/config.yaml)."
)
    parser.add_argument(
        "--config", "-c", type=str, default=None,
        help="Path to config.yaml (default: <project_root>/conf/config.yaml)"
)
    parser.add_argument(
        "--check-houdini", action="store_true", default=True,
        help="Run the Houdini conflict checks (default: on)"
)
    parser.add_argument(
        "--debug", action="store_true",
        help="Enable debug logging"
)
    return parser


_HOUDINI_ALLOWED_KEYS = {
    "assembler": {
        "enabled", "target_entailment_required", "positive_example_screen",
        "max_candidates_per_epoch", "max_rounds", "solver_call_budget",
        "trigger_on", "mode", "experiment_ack", "use_cores",
    },
    "relative_induction": {
        "enabled", "memory_designs", "max_slices", "max_slices_per_obligation",
        "local_check_budget", "fallback_to_monolithic",
        "positive_example_screen_required",
    },
    "kill_switch": {"enabled", "reason"},
    "aig": {"enabled"},
}


def _check_houdini_config(config: dict):
    """C5: conflict checks for the opt-in Houdini surface.  Returns errors."""
    errors = []
    sg = config.get("sat_gating")
    if not isinstance(sg, dict):
        return errors
    hg = sg.get("houdini")
    if hg is None:
        return errors
    if not isinstance(hg, dict):
        return ["sat_gating.houdini must be a mapping"]

    unknown_sections = set(hg) - set(_HOUDINI_ALLOWED_KEYS)
    if unknown_sections:
        errors.append(f"unknown keys under sat_gating.houdini: {sorted(unknown_sections)}")
    for _sec, _allowed in _HOUDINI_ALLOWED_KEYS.items():
        _sub = hg.get(_sec)
        if isinstance(_sub, dict):
            _unk = set(_sub) - _allowed
            if _unk:
                errors.append(
                    f"unknown keys under sat_gating.houdini.{_sec}: {sorted(_unk)}")

    asm = hg.get("assembler") or {}
    rel = hg.get("relative_induction") or {}
    ks = hg.get("kill_switch") or {}

    if asm.get("enabled") and not config.get("sat_gating_enabled", False):
        errors.append("sat_gating.houdini.assembler.enabled is true while "
                      "sat_gating_enabled (top-level master switch) is false")
    if rel.get("enabled") and not asm.get("enabled"):
        errors.append("sat_gating.houdini.relative_induction.enabled requires "
                      "sat_gating.houdini.assembler.enabled")
    aig = hg.get("aig") or {}
    ab = sg.get("aig_backend") or {}
    if aig.get("enabled") and not ab.get("enabled"):
        errors.append("sat_gating.houdini.aig.enabled requires "
                      "sat_gating.aig_backend.enabled")
    if (asm.get("target_entailment_required") is False
            and not asm.get("experiment_ack", False)):
        errors.append("sat_gating.houdini.assembler.target_entailment_required=false "
                      "requires experiment_ack: true")
    if (asm.get("positive_example_screen") is False
            and rel.get("memory_designs")):
        errors.append("sat_gating.houdini.assembler.positive_example_screen=false "
                      "together with relative_induction.memory_designs: true")
    if ks.get("enabled") and not ks.get("reason"):
        errors.append("sat_gating.houdini.kill_switch.enabled=true requires a reason")
    if (asm.get("mode") == "property_directed"
            and asm.get("target_entailment_required") is False):
        errors.append("sat_gating.houdini.assembler.mode=property_directed "
                      "requires target_entailment_required: true")
    if asm.get("mode") not in (None, "classic_largest", "property_directed"):
        errors.append(f"unknown sat_gating.houdini.assembler.mode "
                      f"{asm.get('mode')!r}")
    return errors


def _check_verification_config(config: dict):
    """Validate ``verification.mc_prover`` (and deprecated fallbacks)."""
    errors = []
    ver = config.get("verification")
    if not isinstance(ver, dict):
        return errors
    mc_prover = ver.get("mc_prover")
    if isinstance(mc_prover, str):
        norm = mc_prover.strip().lower().replace("-", "_")
        if norm not in ("bmc", "induction", "abc_pdr", "ric3", "houdini"):
            errors.append(
                f"verification.mc_prover must be one of bmc, induction, "
                f"abc_pdr, ric3, houdini, got {mc_prover!r}")
    # deprecated keys
    ic3_backend = ver.get("ic3_backend")
    if isinstance(ic3_backend, str):
        norm = ic3_backend.strip().lower().replace("-", "_")
        if norm not in ("abc_pdr", "ric3", "houdini"):
            errors.append(
                f"verification.ic3_backend (deprecated) must be 'abc_pdr', "
                f"'ric3', or 'houdini', got {ic3_backend!r}")
    mc_engine = ver.get("mc_engine")
    if mc_engine is not None and mc_engine not in ("bmc", "induction"):
        errors.append(
            f"verification.mc_engine (deprecated) must be 'bmc' or "
            f"'induction', got {mc_engine!r}")
    return errors


def validate_config(config_path: Path, verbose: bool = True,
                    check_houdini: bool = True) -> bool:
    """
    Validate the configuration file for conflicts and correctness.

    Args:
        config_path: Path to the configuration file.
        verbose: If True, print validation results to stdout.

    Returns:
        True if the configuration is valid, False otherwise.
    """
    errors = []
    warnings = []

    if not config_path.exists():
        errors.append(f"Configuration file not found: {config_path}")
        return False

    try:
        with open(config_path, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f)
    except yaml.YAMLError as e:
        errors.append(f"YAML parsing error: {e}")
        return False
    except Exception as e:
        errors.append(f"Failed to read configuration: {e}")
        return False

    if not isinstance(config, dict):
        errors.append("Configuration root must be a dictionary")
        return False

    perf_enabled = config.get("proof", {}).get("perf", {}).get("enabled", False)
    use_library = config.get("provers", {}).get("koika", {}).get("use_proof_library", True)

    if perf_enabled and use_library:
        errors.append(
            "Configuration conflict detected:\n"
            "  - proof.perf.enabled = true\n"
            "  - provers.koika.use_proof_library = true\n\n"
            "These settings are mutually exclusive.\n"
            "The cached PROOF_LIBRARY bypasses the PERF traversal entirely, "
            "preventing reflective exploration.\n\n"
            "To fix, choose one of the following:\n"
            "  1. Run PERF: Set 'use_proof_library: false' in the koika prover config.\n"
            "  2. Use cached proofs: Set 'perf.enabled: false' in the proof config."
)

    if perf_enabled:
        llm_cfg = config.get("llm", {})
        provider = llm_cfg.get("provider", "").lower()
        model = llm_cfg.get("model", "")

        if not provider:
            warnings.append(
                "PERF is enabled but 'llm.provider' is not set.\n"
                "PERF requires an LLM for generation and reflection.\n"
                "Please set 'llm.provider' (e.g., 'ollama', 'openai', 'anthropic')."
)

        if not model:
            warnings.append(
                "PERF is enabled but 'llm.model' is not set.\n"
                "Please set 'llm.model' (e.g., 'qwen3.5:27b', 'gpt-4')."
)

        supported = {"ollama", "openai", "anthropic", "deepseek"}
        if provider and provider not in supported:
            warnings.append(
                f"Unsupported LLM provider '{provider}'. "
                f"Supported providers: {', '.join(sorted(supported))}"
)

        if provider in ("openai", "anthropic", "deepseek"):
            from isir.backends.llm_client import resolve_api_key
            if not resolve_api_key(provider, llm_cfg.get("api_key")):
                env_name = {
                    "openai": "OPENAI_API_KEY",
                    "anthropic": "ANTHROPIC_API_KEY",
                    "deepseek": "DEEPSEEK_API_KEY",
                }[provider]
                warnings.append(
                    f"LLM provider '{provider}' requires an API key, but neither "
                    f"'llm.api_key' nor the '{env_name}' environment variable is set.\n"
                    f"Set {env_name} or llm.api_key in config.yaml."
)

    if perf_enabled:
        perf_cfg = config.get("proof", {}).get("perf", {})
        beam = perf_cfg.get("beam_size", 3)
        branches = perf_cfg.get("branches_per_node", 4)
        depth = perf_cfg.get("depth_limit", 3)
        dims = perf_cfg.get("dimensions", [])

        if not isinstance(beam, int) or beam < 1:
            errors.append(f"'beam_size' must be a positive integer, got {beam}")
        if not isinstance(branches, int) or branches < 1:
            errors.append(f"'branches_per_node' must be a positive integer, got {branches}")
        if not isinstance(depth, int) or depth < 1:
            errors.append(f"'depth_limit' must be a positive integer, got {depth}")
        if not dims:
            warnings.append("'dimensions' list is empty. Using defaults: subgoal_reduction, trace_alignment, syntactic_purity")
        if not isinstance(dims, list):
            errors.append("'dimensions' must be a list of strings")

    if check_houdini:
        errors.extend(_check_houdini_config(config))
    errors.extend(_check_verification_config(config))

    if verbose:
        print()
        print("=" * 60)
        print("  InterScope Configuration Validation")
        print("=" * 60)
        print(f"  Config file: {config_path}")
        print(f"  PERF enabled: {perf_enabled}")
        print(f"  Proof library: {'enabled' if use_library else 'disabled'}")
        print()

        if errors:
            print(f"  {RED if sys.stdout.isatty() else ''}[ERROR]{RESET if sys.stdout.isatty() else ''} {len(errors)} configuration error(s) found:")
            for error in errors:
                print(f"    - {error}")
            print()

        if warnings:
            print(f"  {YELLOW if sys.stdout.isatty() else ''}[WARNING]{RESET if sys.stdout.isatty() else ''} {len(warnings)} configuration warning(s):")
            for warning in warnings:
                print(f"    - {warning}")
            print()

        if not errors and not warnings:
            print("  [SUCCESS] Configuration is valid.")
        elif not errors:
            print("  [SUCCESS] No errors found (warnings are informational).")
        else:
            print("  [FAILED] Configuration has errors. Please fix them and try again.")

        print("=" * 60)
        print()

    return len(errors) == 0


def main() -> int:
    """Execute the validate-config command."""
    parser = _setup_arg_parser()
    args = parser.parse_args()

    log_level = "DEBUG" if args.debug else "INFO"
    setup_logging(level=log_level)

    if args.config:
        config_path = Path(args.config).resolve()
    else:
        config_path = get_project_root() / "conf" / "config.yaml"

    valid = validate_config(config_path, verbose=True)
    return 0 if valid else 1


if __name__ == "__main__":
    sys.exit(main())
