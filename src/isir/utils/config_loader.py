# src/isir/utils/config_loader.py
#
# Loads configuration from conf/config.yaml, supports environment variable
# substitution, and provides singleton access to configuration for the
# InterScope project.

import os
import re
import yaml
from pathlib import Path
from typing import Any, Dict, Optional

_CONFIG: Optional[Dict[str, Any]] = None
_PROJECT_ROOT: Optional[Path] = None


def _find_project_root() -> Path:
    """
    Find the project root directory by looking for 'conf/config.yaml'
    or a marker file (e.g., 'run.sh', 'LICENSE').
    Starts from the current working directory and walks upwards.
    """
    current = Path.cwd()
    for parent in [current] + list(current.parents):
        if (parent / "conf" / "config.yaml").exists():
            return parent

    return current


def _substitute_env_vars(value: Any) -> Any:
    """
    Recursively substitute environment variables in strings of the form ${VAR_NAME}.
    """
    if isinstance(value, str):
        pattern = r'\${([^}]+)}'
        def replacer(match):
            var_name = match.group(1)
            return os.environ.get(var_name, match.group(0))
        return re.sub(pattern, replacer, value)
    elif isinstance(value, dict):
        return {k: _substitute_env_vars(v) for k, v in value.items()}
    elif isinstance(value, list):
        return [_substitute_env_vars(item) for item in value]
    else:
        return value


def _validate_config(config: Dict[str, Any]) -> None:
    """
    Validate the configuration for PERF compatibility.

    Checks the critical conflict: PERF enabled with use_proof_library.

    Args:
        config: The loaded configuration dictionary.

    Raises:
        ValueError: If PERF is enabled but use_proof_library is also true.
    """
    perf_enabled = config.get("proof", {}).get("perf", {}).get("enabled", False)
    use_library = config.get("provers", {}).get("koika", {}).get(
        "use_proof_library", True
)

    if perf_enabled and use_library:
        raise ValueError(
            "Configuration conflict: PERF enabled but use_proof_library is true.\n"
            "PERF requires 'provers.koika.use_proof_library: false' to prevent cache bypass.\n"
            "To fix:\n"
            "  - Set 'proof.perf.enabled: false' to disable PERF, OR\n"
            "  - Set 'provers.koika.use_proof_library: false' to enable PERF."
)


_HOUDINI_DEFAULTS = {
    "assembler": {
        "enabled": True,
        "target_entailment_required": True,
        "positive_example_screen": True,
        "use_cores": True,
        "max_candidates_per_epoch": 64,
        "max_rounds": 16,
        "solver_call_budget": 200,
        "trigger_on": ["PARK", "FORWARD"],
        "mode": "property_directed",
        "experiment_ack": False,
    },
    "relative_induction": {
        "enabled": False,
        "memory_designs": False,
        "max_slices": 32,
        "max_slices_per_obligation": 32,
        "local_check_budget": 64,
        "fallback_to_monolithic": True,
        "positive_example_screen_required": True,
    },
    "aig": {
        "enabled": False,
    },
    "kill_switch": {"enabled": False, "reason": ""},
}

# AIG-based sat-gating (top-level sat_gating.aig_backend.enabled): route the
# gate through an And-Inverter Graph + ABC instead of CNF/SMT.  DEPRECATED:
# performance-negative (~1.07x slower); the clean-AIGER value is served by
# sequential_aiger/mine_isir_invariants.
_AIG_BACKEND_DEFAULTS = {"enabled": False}

# REPORT_CEX pruning master switch (sat_gating.cex_probe.enabled): base-entail
# SAT + reachable CTI -> REPORT_CEX.  Default on.
_CEX_PROBE_DEFAULTS = {"enabled": True}

# CTI reachability probe (sat_gating.cti_probe.enabled): resolve IND_STEP SAT
# into REPORT_CEX (reachable) vs FORWARD (spurious).  Sub-switch of cex_probe.
_CTI_PROBE_DEFAULTS = {"enabled": True}

_HOUDINI_DEPENDS_ON = {
    "sat_gating.houdini.assembler.enabled": ["sat_gating_enabled"],
    "sat_gating.houdini.relative_induction.enabled":
        ["sat_gating.houdini.assembler.enabled"],
    "sat_gating.houdini.aig.enabled": ["sat_gating.aig_backend.enabled"],
}
_HOUDINI_FLAG_OWNER = "sat-gating"


def _build_houdini_flag_registry():
    """C1 typed flag registry: metadata for every Houdini flag."""
    reg = {}
    for sec, vals in _HOUDINI_DEFAULTS.items():
        for k, v in vals.items():
            name = f"sat_gating.houdini.{sec}.{k}"
            if isinstance(v, bool):
                typ = "bool"
            elif isinstance(v, int):
                typ = "int"
            elif isinstance(v, list):
                typ = "list"
            else:
                typ = "enum" if k == "mode" else "string"
            is_kill = sec == "kill_switch"
            reg[name] = {
                "type": typ,
                "default": v,
                "safety": "kill-switch" if is_kill else "experimental",
                "owner": _HOUDINI_FLAG_OWNER,
                "depends_on": list(_HOUDINI_DEPENDS_ON.get(name, [])),
            }
    return reg


HOUDINI_FLAG_REGISTRY = _build_houdini_flag_registry()


def _apply_houdini_defaults(config: Dict[str, Any]) -> Dict[str, Any]:
    """Default the opt-in Houdini surface (all paths default OFF)."""
    sg = config.setdefault("sat_gating", {})
    if not isinstance(sg, dict):
        return config
    ab = sg.setdefault("aig_backend", {})
    for k, v in _AIG_BACKEND_DEFAULTS.items():
        ab.setdefault(k, v)
    cxp = sg.setdefault("cex_probe", {})
    for k, v in _CEX_PROBE_DEFAULTS.items():
        cxp.setdefault(k, v)
    cp = sg.setdefault("cti_probe", {})
    for k, v in _CTI_PROBE_DEFAULTS.items():
        cp.setdefault(k, v)
    hg = sg.setdefault("houdini", {})
    for section, defaults in _HOUDINI_DEFAULTS.items():
        sub = hg.setdefault(section, {})
        for k, v in defaults.items():
            sub.setdefault(k, v)
    return config


def _apply_houdini_env_overrides(config: Dict[str, Any]) -> Dict[str, Any]:
    """INTERSCOPE_HOUDINI_* overrides (same pattern as the PERF overrides)."""
    hg = config.setdefault("sat_gating", {}).setdefault("houdini", {})
    asm = hg.setdefault("assembler", {})
    rel = hg.setdefault("relative_induction", {})
    ks = hg.setdefault("kill_switch", {})
    truthy = lambda v: str(v).lower() in ("true", "1", "yes", "on")

    if "INTERSCOPE_HOUDINI_ASSEMBLER" in os.environ:
        asm["enabled"] = truthy(os.environ["INTERSCOPE_HOUDINI_ASSEMBLER"])
    if "INTERSCOPE_HOUDINI_RELATIVE_INDUCTION" in os.environ:
        rel["enabled"] = truthy(os.environ["INTERSCOPE_HOUDINI_RELATIVE_INDUCTION"])
    if "INTERSCOPE_HOUDINI_KILL" in os.environ:
        ks["enabled"] = truthy(os.environ["INTERSCOPE_HOUDINI_KILL"])
    if "INTERSCOPE_HOUDINI_MODE" in os.environ:
        asm["mode"] = os.environ["INTERSCOPE_HOUDINI_MODE"].strip()
    if "INTERSCOPE_HOUDINI_NO_TARGET_FILTER" in os.environ:
        asm["target_entailment_required"] = \
            not truthy(os.environ["INTERSCOPE_HOUDINI_NO_TARGET_FILTER"])
    return config


def apply_houdini_cli_overrides(config: Dict[str, Any], args) -> Dict[str, Any]:
    """Apply the Houdini CLI flags (highest precedence: CLI > env > config)."""
    hg = config.setdefault("sat_gating", {}).setdefault("houdini", {})
    asm = hg.setdefault("assembler", {})
    rel = hg.setdefault("relative_induction", {})
    ks = hg.setdefault("kill_switch", {})
    if getattr(args, "houdini_assembler", False):
        asm["enabled"] = True
    if getattr(args, "houdini_no_target_filter", False):
        asm["target_entailment_required"] = False
    if getattr(args, "relative_induction", False):
        rel["enabled"] = True
    if getattr(args, "relative_induction_memory", False):
        rel["memory_designs"] = True
    if getattr(args, "houdini_mode", None):
        asm["mode"] = args.houdini_mode
    if getattr(args, "houdini_kill_switch", False):
        ks["enabled"] = True
    return config


def _apply_perf_env_overrides(config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Apply PERF environment variable overrides to the configuration.

    Supported environment variables:
      PERF_ENABLED                         (true/false)
      PERF_BEAM_SIZE                       (int)
      PERF_BRANCHES                        (int, branches_per_node)
      PERF_DEPTH                           (int, depth_limit)
      PERF_DIMENSIONS                      (comma-separated list)
      PERF_PRIMARY_DIMENSION               (str)
      PERF_TEMPERATURE                     (float, generation_temperature)
      PERF_MAX_WORKERS                     (int)
      PERF_TIMEOUT_NODE                    (int, timeout_per_node)
      PERF_TOURNAMENT_SIZE                 (int, scoring_tournament_size)
      PERF_ALWAYS_VERIFY                   (true/false, always_verify_children)
      PERF_MAX_TOOL_FAILURES               (int, max_tool_failures_before_fallback)
      PERF_FAST_FAILURE_DIAGNOSTICS        (true/false, enable_fast_failure_diagnostics)
      PERF_COQC_TIMEOUT                    (int, coqc_timeout)
      PERF_ON_DEMAND_BACKTRACK             (true/false, on_demand.enabled)
      PERF_REFLECTION_QUALITY_WINDOW       (int, reflection_quality_window)
      PERF_MIN_REFLECTION_QUALITY          (float, min_reflection_quality)
      PERF_MAX_REFLECTION_RETRIES          (int, max_reflection_retries)
    """
    perf_cfg = config.setdefault("proof", {}).setdefault("perf", {})

    if "PERF_ENABLED" in os.environ:
        val = os.environ["PERF_ENABLED"].lower()
        perf_cfg["enabled"] = val in ("true", "1", "yes")

    if "PERF_TRY_SKELETON_FIRST" in os.environ:
        val = os.environ["PERF_TRY_SKELETON_FIRST"].lower()
        perf_cfg["try_skeleton_first"] = val in ("true", "1", "yes")

    if "PERF_BEAM_SIZE" in os.environ:
        try:
            perf_cfg["beam_size"] = int(os.environ["PERF_BEAM_SIZE"])
        except ValueError:
            pass

    if "PERF_BRANCHES" in os.environ:
        try:
            perf_cfg["branches_per_node"] = int(os.environ["PERF_BRANCHES"])
        except ValueError:
            pass

    if "PERF_DEPTH" in os.environ:
        try:
            perf_cfg["depth_limit"] = int(os.environ["PERF_DEPTH"])
        except ValueError:
            pass

    if "PERF_DIMENSIONS" in os.environ:
        dims = [d.strip() for d in os.environ["PERF_DIMENSIONS"].split(",") if d.strip()]
        if dims:
            perf_cfg["dimensions"] = dims

    if "PERF_PRIMARY_DIMENSION" in os.environ:
        perf_cfg["primary_dimension"] = os.environ["PERF_PRIMARY_DIMENSION"].strip()

    if "PERF_TEMPERATURE" in os.environ:
        try:
            perf_cfg["generation_temperature"] = float(os.environ["PERF_TEMPERATURE"])
        except ValueError:
            pass

    if "PERF_MAX_WORKERS" in os.environ:
        try:
            perf_cfg["max_workers"] = int(os.environ["PERF_MAX_WORKERS"])
        except ValueError:
            pass

    if "PERF_TIMEOUT_NODE" in os.environ:
        try:
            perf_cfg["timeout_per_node"] = int(os.environ["PERF_TIMEOUT_NODE"])
        except ValueError:
            pass

    if "PERF_TOURNAMENT_SIZE" in os.environ:
        try:
            perf_cfg["scoring_tournament_size"] = int(os.environ["PERF_TOURNAMENT_SIZE"])
        except ValueError:
            pass

    if "PERF_ALWAYS_VERIFY" in os.environ:
        val = os.environ["PERF_ALWAYS_VERIFY"].lower()
        perf_cfg["always_verify_children"] = val in ("true", "1", "yes")

    if "PERF_MAX_TOOL_FAILURES" in os.environ:
        try:
            perf_cfg["max_tool_failures_before_fallback"] = int(os.environ["PERF_MAX_TOOL_FAILURES"])
        except ValueError:
            pass

    if "PERF_FAST_FAILURE_DIAGNOSTICS" in os.environ:
        val = os.environ["PERF_FAST_FAILURE_DIAGNOSTICS"].lower()
        perf_cfg["enable_fast_failure_diagnostics"] = val in ("true", "1", "yes")

    if "PERF_COQC_TIMEOUT" in os.environ:
        try:
            perf_cfg["coqc_timeout"] = int(os.environ["PERF_COQC_TIMEOUT"])
        except ValueError:
            pass

    if "PERF_ON_DEMAND_BACKTRACK" in os.environ:
        val = os.environ["PERF_ON_DEMAND_BACKTRACK"].lower()
        on_demand_cfg = perf_cfg.setdefault("backtracking", {}).setdefault("on_demand", {})
        on_demand_cfg["enabled"] = val in ("true", "1", "yes")

    if "PERF_REFLECTION_QUALITY_WINDOW" in os.environ:
        try:
            perf_cfg["reflection_quality_window"] = int(os.environ["PERF_REFLECTION_QUALITY_WINDOW"])
        except ValueError:
            pass

    if "PERF_MIN_REFLECTION_QUALITY" in os.environ:
        try:
            perf_cfg["min_reflection_quality"] = float(os.environ["PERF_MIN_REFLECTION_QUALITY"])
        except ValueError:
            pass

    if "PERF_MAX_REFLECTION_RETRIES" in os.environ:
        try:
            perf_cfg["max_reflection_retries"] = int(os.environ["PERF_MAX_REFLECTION_RETRIES"])
        except ValueError:
            pass

    return config


def _apply_llm_env_overrides(config: Dict[str, Any]) -> Dict[str, Any]:
    """Apply LLM provider/model environment overrides (for multi-model runs).

    Supported:
      LLM_PROVIDER  (e.g. "openai", "deepseek", "anthropic", "ollama")
      LLM_MODEL     (e.g. "gpt-6-sol-pro", "claude-opus-5.5", "deepseek-chat")

    The API key and base URL are already resolved at client-build time from
    ``<PROVIDER>_API_KEY`` / ``<PROVIDER>_API_BASE``.
    """
    llm = config.setdefault("llm", {})
    if "LLM_PROVIDER" in os.environ:
        llm["provider"] = os.environ["LLM_PROVIDER"].strip()
    if "LLM_MODEL" in os.environ:
        llm["model"] = os.environ["LLM_MODEL"].strip()
    return config


def deep_merge_configs(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """
    Recursively merge *override* into *base*.

    - For keys that are dictionaries in both, merge recursively.
    - For keys that are lists in both, replace the list (override wins).
    - For all other cases, the override value replaces the base value.

    Args:
        base: The base configuration dictionary.
        override: The dictionary containing overrides.

    Returns:
        A new merged dictionary (the original ``base`` is not modified).
    """
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = deep_merge_configs(result[key], value)
        else:
            result[key] = value
    return result


def load_external_config(filepath: Path) -> Dict[str, Any]:
    """
    Load a YAML configuration file from *filepath* and return it as a dictionary.

    Args:
        filepath: Path to the YAML file.

    Returns:
        The parsed dictionary.

    Raises:
        FileNotFoundError: If the file does not exist.
        yaml.YAMLError: If the YAML is malformed.
    """
    if not filepath.exists():
        raise FileNotFoundError(f"External configuration file not found: {filepath}")
    with open(filepath, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    if not isinstance(raw, dict):
        raise ValueError(f"External configuration file must be a dictionary: {filepath}")
    return _substitute_env_vars(raw)


def load_config(
    config_path: Optional[Path] = None,
    force_reload: bool = False,
    external_config_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Load the InterScope configuration file, optionally merging an external config.

    Args:
        config_path: Path to config.yaml. If None, uses <project_root>/conf/config.yaml,
                     unless the environment variable ISIR_CONFIG is set.
        force_reload: If True, reload the configuration even if already loaded.
        external_config_path: Optional path to an additional YAML file whose
                              contents will be deep‑merged into the main config.

    Returns:
        Dictionary containing the configuration.

    Raises:
        FileNotFoundError: If the configuration file does not exist.
        yaml.YAMLError: If the YAML file is malformed.
        ValueError: If configuration validation fails.
    """
    global _CONFIG, _PROJECT_ROOT

    if _CONFIG is not None and not force_reload and external_config_path is None:
        return _CONFIG

    if config_path is None:
        env_path = os.environ.get("ISIR_CONFIG")
        if env_path:
            config_path = Path(env_path)
        else:
            if _PROJECT_ROOT is None:
                _PROJECT_ROOT = _find_project_root()
            config_path = _PROJECT_ROOT / "conf" / "config.yaml"

    if not config_path.exists():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")

    with open(config_path, "r", encoding="utf-8") as f:
        raw_config = yaml.safe_load(f)

    config = _substitute_env_vars(raw_config)

    config.setdefault("sat_gating_enabled", True)

    config.setdefault("llm", {})
    config["llm"].setdefault("temperature", 0.2)
    config["llm"].setdefault("max_tokens", 2048)
    config["llm"].setdefault("timeout", 120)
    config["llm"].setdefault("retries", 3)

    config.setdefault("provers", {})
    for prover in ["koika", "acl2"]:
        config["provers"].setdefault(prover, {})
        config["provers"][prover].setdefault("enabled", True)
        config["provers"][prover].setdefault("lemma_mining", True)
        config["provers"][prover].setdefault("prove", {})

        if prover == "koika":
            config["provers"]["koika"].setdefault("use_proof_library", True)
            config["provers"]["koika"].setdefault("use_mc_lemmas", False)
            prove_cfg = config["provers"]["koika"]["prove"]
            prove_cfg.setdefault("skill", "rocq-mcp")
            prove_cfg.setdefault("coq_tactic_hints", [
                "induction", "simpl", "auto", "eauto",
                "rewrite", "inversion", "subst",
                "destruct", "split", "lia", "nia"
            ])
            prove_cfg.setdefault("proof_timeout", 600)
            prove_cfg.setdefault("max_consecutive_failures", 10)
            prove_cfg.setdefault("max_steps", 80)
            prove_cfg.setdefault("pre_simplify", True)
            prove_cfg.setdefault("invariant_mining", True)
            prove_cfg.setdefault("skeleton_reflection", True)
            prove_cfg.setdefault("skeleton_step_tactics", [])
            prove_cfg.setdefault("skeleton_max_depth", 3)
            prove_cfg.setdefault("skeleton_enabled", True)
            prove_cfg.setdefault("coqc_fallback", True)
            prove_cfg.setdefault("use_rocq_mcp", True)

        elif prover == "acl2":
            prove_cfg = config["provers"]["acl2"]["prove"]
            prove_cfg.setdefault("skill", "acl2_builtin")
            prove_cfg.setdefault("hint_classes", ["rewrite", "linear", "induct"])
            prove_cfg.setdefault("skolem_depth", 2)
            prove_cfg.setdefault("defun_sk_enabled", True)

    config.setdefault("verification", {})
    verification_defaults = {
        "default_backend": "koika_acl2_mc",
        "bmc_max_depth": 100,
        "ic3_max_steps": 1000,
        "simulation_cycles": 1000,
        "formal_timeout": 300,
        "reachability_timeout": 1800,
        "mc_prover": "ric3",
        "split_monolithic_rules": False,
        "rule_split_attribute": "split"
    }
    for key, default in verification_defaults.items():
        config["verification"].setdefault(key, default)

    config.setdefault("proof", {})
    config["proof"].setdefault("max_repair_attempts", 5)

    perf_defaults = {
        "enabled": False,
        "beam_size": 3,
        "branches_per_node": 4,
        "depth_limit": 3,
        "dimensions": ["subgoal_reduction", "trace_alignment", "syntactic_purity"],
        "primary_dimension": "subgoal_reduction",
        "scoring_tournament_size": 2,
        "generation_temperature": 0.4,
        "always_verify_children": True,
        "max_workers": 4,
        "timeout_per_node": 300,
        "trace_alignment_weight": 0.6,
        "try_skeleton_first": True,
        "temperature_decay": 0.0,
        "temperature_min": 0.1,
        "early_stop_patience": 0,
        "early_stop_min_improvement": 0.01,
        "use_template_generator": False,
        "max_tool_failures_before_fallback": 3,
        "enable_fast_failure_diagnostics": True,
        "coqc_timeout": 300,
        # Reflection quality parameters
        "reflection_quality_window": 2,
        "min_reflection_quality": 0.2,
        "max_reflection_retries": 2,
        # Beam robustness and repair persistence
        "min_beam_size": 2,
        "perf_light_repair_attempts": 2,
    }
    config["proof"].setdefault("perf", {})
    for key, default in perf_defaults.items():
        config["proof"]["perf"].setdefault(key, default)

    config.setdefault("lifting", {})
    lifting_defaults = {
        "vcd_parser": "builtin",
        "default_mapping_file": "build/rtl/mapping.json",
        "llm_lifter_enabled": True,
        "llm_lifter_confidence_threshold": 0.7
    }
    for key, default in lifting_defaults.items():
        config["lifting"].setdefault(key, default)

    config.setdefault("evidence", {})
    config["evidence"].setdefault("db_path", "build/evidence.db")
    config["evidence"].setdefault("auto_commit", True)

    config.setdefault("logging", {})
    config["logging"].setdefault("level", "INFO")

    config.setdefault("directories", {})
    dir_defaults = {
        "build": "build",
        "rtl": "build/rtl",
        "traces": "build/traces",
        "logs": "build/logs",
        "temp": "build/temp",
        "verify": "build/verify",
        "tools": "third_party"
    }
    for key, default in dir_defaults.items():
        config["directories"].setdefault(key, default)

    _apply_houdini_defaults(config)
    config = _apply_perf_env_overrides(config)
    config = _apply_llm_env_overrides(config)

    if external_config_path is not None:
        external = load_external_config(external_config_path)
        config = deep_merge_configs(config, external)

    # Houdini env overrides after the external merge: C2 precedence is
    # CLI > env > config file (incl. external) > defaults.
    config = _apply_houdini_env_overrides(config)

    _validate_config(config)

    _CONFIG = config
    return config


def get_config(key: Optional[str] = None, default: Any = None) -> Any:
    """
    Get a configuration value by dot-separated key (e.g., "llm.provider").

    Args:
        key: Dot-separated path to the configuration value. If None, returns the whole config.
        default: Value to return if the key is not found.

    Returns:
        Configuration value or the full config dict if key is None.
    """
    config = load_config()
    if key is None:
        return config

    parts = key.split(".")
    current = config
    for part in parts:
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return default
    return current


def get_project_root() -> Path:
    """
    Return the absolute path to the project root (where conf/ and src/ live).
    """
    global _PROJECT_ROOT
    if _PROJECT_ROOT is None:
        _PROJECT_ROOT = _find_project_root()
    return _PROJECT_ROOT


def reload_config() -> Dict[str, Any]:
    """
    Force a reload of the configuration.

    Returns:
        The newly loaded configuration dictionary.
    """
    return load_config(force_reload=True)


def houdini_config_hash(config: Dict[str, Any]) -> str:
    """Stable short hash of the resolved Houdini flag state (C6 telemetry)."""
    import hashlib
    import json
    hg = (config.get("sat_gating") or {}).get("houdini") or {}
    blob = json.dumps(hg, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def format_houdini_config(config: Dict[str, Any]) -> list:
    """The resolved Houdini flag state, one ``key=value`` line (not raw YAML)."""
    hg = (config.get("sat_gating") or {}).get("houdini") or {}
    asm = hg.get("assembler") or {}
    rel = hg.get("relative_induction") or {}
    ks = hg.get("kill_switch") or {}
    return [
        f"houdini.assembler.enabled={asm.get('enabled', False)}",
        f"houdini.assembler.mode={asm.get('mode', 'property_directed')}",
        f"houdini.assembler.target_entailment_required={asm.get('target_entailment_required', True)}",
        f"houdini.assembler.positive_example_screen={asm.get('positive_example_screen', True)}",
        f"houdini.assembler.max_candidates_per_epoch={asm.get('max_candidates_per_epoch')}",
        f"houdini.assembler.max_rounds={asm.get('max_rounds')}",
        f"houdini.assembler.solver_call_budget={asm.get('solver_call_budget')}",
        f"houdini.relative_induction.enabled={rel.get('enabled', False)}",
        f"houdini.relative_induction.memory_designs={rel.get('memory_designs', False)}",
        f"houdini.kill_switch.enabled={ks.get('enabled', False)}",
    ]


