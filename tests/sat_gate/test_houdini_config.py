# tests/sat_gate/test_houdini_config.py

from isir.utils.config_loader import (
    _apply_houdini_defaults, _apply_houdini_env_overrides,
    apply_houdini_cli_overrides,
)


def test_houdini_defaults_after_go():
    cfg = _apply_houdini_defaults({})
    h = cfg["sat_gating"]["houdini"]
    assert h["assembler"]["enabled"] is True
    assert h["relative_induction"]["enabled"] is False
    assert h["kill_switch"]["enabled"] is False
    assert h["assembler"]["mode"] == "property_directed"
    assert h["assembler"]["target_entailment_required"] is True
    assert h["assembler"]["max_candidates_per_epoch"] == 64


def test_houdini_env_overrides(monkeypatch):
    cfg = _apply_houdini_defaults({})
    monkeypatch.setenv("INTERSCOPE_HOUDINI_ASSEMBLER", "1")
    monkeypatch.setenv("INTERSCOPE_HOUDINI_KILL", "1")
    monkeypatch.setenv("INTERSCOPE_HOUDINI_MODE", "classic_largest")
    _apply_houdini_env_overrides(cfg)
    h = cfg["sat_gating"]["houdini"]
    assert h["assembler"]["enabled"] is True
    assert h["kill_switch"]["enabled"] is True
    assert h["assembler"]["mode"] == "classic_largest"


def test_houdini_cli_flags_parse_and_override():
    from isir.cli.verify import _setup_arg_parser
    cfg = _apply_houdini_defaults({})
    args = _setup_arg_parser().parse_args([
        "x.isir", "--houdini-assembler", "--relative-induction",
        "--relative-induction-memory", "--houdini-mode", "classic_largest",
        "--houdini-kill-switch", "--houdini-no-target-filter",
    ])
    apply_houdini_cli_overrides(cfg, args)
    h = cfg["sat_gating"]["houdini"]
    assert h["assembler"]["enabled"] is True
    assert h["assembler"]["target_entailment_required"] is False
    assert h["assembler"]["mode"] == "classic_largest"
    assert h["relative_induction"]["enabled"] is True
    assert h["relative_induction"]["memory_designs"] is True
    assert h["kill_switch"]["enabled"] is True


def _houdini(**over):
    import copy
    from isir.utils.config_loader import _HOUDINI_DEFAULTS
    h = copy.deepcopy(_HOUDINI_DEFAULTS)
    for sec, vals in over.items():
        h.setdefault(sec, {}).update(vals)
    return {"sat_gating_enabled": True, "sat_gating": {"houdini": h}}


def test_validate_houdini_conflicts():
    from isir.cli.validate_config import _check_houdini_config

    cfg = _houdini(assembler={"enabled": True})
    cfg["sat_gating_enabled"] = False
    assert any("master switch" in e for e in _check_houdini_config(cfg))

    assert any("relative_induction" in e for e in _check_houdini_config(
        _houdini(assembler={"enabled": False},
                 relative_induction={"enabled": True})))
    assert any("experiment_ack" in e for e in _check_houdini_config(
        _houdini(assembler={"enabled": True, "target_entailment_required": False})))
    assert any("positive_example_screen" in e for e in _check_houdini_config(
        _houdini(assembler={"enabled": True, "positive_example_screen": False},
                 relative_induction={"memory_designs": True})))
    assert any("reason" in e for e in _check_houdini_config(
        _houdini(kill_switch={"enabled": True})))
    assert any("property_directed" in e for e in _check_houdini_config(
        _houdini(assembler={"enabled": True, "target_entailment_required": False,
                            "experiment_ack": True})))
    bad = _houdini()
    bad["sat_gating"]["houdini"]["assembler"]["bogus_key"] = 1
    assert any("unknown keys" in e for e in _check_houdini_config(bad))

    assert _check_houdini_config(_houdini(assembler={"enabled": True})) == []


def test_houdini_config_hash_and_resolved_flag_lines():
    from isir.utils.config_loader import (
        _apply_houdini_defaults, houdini_config_hash, format_houdini_config,
    )
    c1 = _apply_houdini_defaults({})
    c2 = _apply_houdini_defaults({})
    assert houdini_config_hash(c1) == houdini_config_hash(c2)
    c2["sat_gating"]["houdini"]["assembler"]["enabled"] = False
    assert houdini_config_hash(c1) != houdini_config_hash(c2)
    lines = format_houdini_config(c1)
    assert any(l.startswith("houdini.assembler.enabled=") for l in lines)
    assert any(l.startswith("houdini.kill_switch.enabled=") for l in lines)


def test_houdini_flag_registry_matches_defaults():
    from isir.utils.config_loader import (
        HOUDINI_FLAG_REGISTRY, _HOUDINI_DEFAULTS,
    )
    n = 0
    for sec, vals in _HOUDINI_DEFAULTS.items():
        for k, v in vals.items():
            rec = HOUDINI_FLAG_REGISTRY[f"sat_gating.houdini.{sec}.{k}"]
            assert rec["default"] == v
            assert rec["type"] in ("bool", "int", "list", "string", "enum")
            assert rec["safety"] in ("experimental", "kill-switch")
            assert rec["owner"]
            n += 1
    assert n == len(HOUDINI_FLAG_REGISTRY)
    assert HOUDINI_FLAG_REGISTRY[
        "sat_gating.houdini.assembler.enabled"]["depends_on"] == ["sat_gating_enabled"]


def test_houdini_env_beats_external_config(tmp_path, monkeypatch):
    from isir.utils.config_loader import load_config
    base = tmp_path / "base.yaml"
    base.write_text("sat_gating_enabled: true\n")
    ext = tmp_path / "ext.yaml"
    ext.write_text("sat_gating:\n  houdini:\n    assembler:\n      enabled: true\n")
    monkeypatch.setenv("INTERSCOPE_HOUDINI_ASSEMBLER", "0")
    cfg = load_config(config_path=base, external_config_path=ext,
                      force_reload=True)
    assert cfg["sat_gating"]["houdini"]["assembler"]["enabled"] is False


