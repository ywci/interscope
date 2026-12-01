# src/isir/lowering/ast_to_isir.py
#
# Canonical conversion from a parsed ISIR AST (parser.ast.Module)
# into the spec dialect (isir.SpecModule).
# All CLI modules and lowering passes should use this single entry point
# to avoid duplicated or inconsistent conversion logic.

from typing import List, Dict, Any, Optional
from isir.dialects.isir import (
    SpecModule, SpecStateOp, SpecRuleOp, SpecPropertyOp, SpecDirectiveOp,
    SpecScheduleOp, Interface
)
from isir.utils.logger import get_logger
from isir.utils import sanitize_design_name

logger = get_logger(__name__)


def convert_ast_to_isir_module(ast_module) -> SpecModule:
    """
    Convert an AST Module (from parser.ast) into a SpecModule.

    This is the single source of truth for the AST → spec dialect lowering.
    Every CLI command (compile, verify, check, lift) should call this function
    instead of writing their own inline converters.

    Args:
        ast_module: The parser.ast.Module instance.

    Returns:
        A fully populated SpecModule.
    """
    spec_mod = SpecModule(
        name=sanitize_design_name(ast_module.name),
        version=getattr(ast_module, 'version', '0.1'),
        parameters=_convert_parameters(getattr(ast_module, 'parameters', [])),
        clocks=_convert_clocks(getattr(ast_module, 'clocks', [])),
        resets=_convert_resets(getattr(ast_module, 'resets', [])),
        inputs=[_convert_interface(i) for i in getattr(ast_module, 'inputs', [])],
        outputs=[_convert_interface(o) for o in getattr(ast_module, 'outputs', [])],
        types=_convert_types(getattr(ast_module, 'types', [])),
        components=_convert_components(getattr(ast_module, 'components', [])),
        fairness=_convert_fairness(getattr(ast_module, 'fairness', []))
)
    # Preserve the original (possibly non-identifier) name; `spec_mod.name` is
    # the sanitised form used for paths and module identifiers.
    if ast_module.name != spec_mod.name:
        spec_mod.source_name = ast_module.name

    # Uninterpreted functions and axioms (lowered to Coq Parameter/Axiom)
    for f in getattr(ast_module, 'functions', []):
        spec_mod.functions.append({
            'name': f.name,
            'params': [{'name': p.name, 'type': p.type} for p in getattr(f, 'params', [])],
            'return': f.return_type,
            'body': getattr(f, 'body', None),
            'recursive': bool(getattr(f, 'recursive', False)),
            'measure': getattr(f, 'measure', None),
            'effect': getattr(f, 'effect', 'pure') or 'pure',
            'contract': getattr(f, 'contract', None),
        })
    for a in getattr(ast_module, 'axioms', []):
        spec_mod.axioms.append({
            'name': a.name,
            'forall': [{'name': v.name, 'type': v.type} for v in getattr(a, 'forall_vars', [])],
            'statement': a.statement,
        })
    for inv in getattr(ast_module, 'invariants', []):
        spec_mod.invariants.append({
            'name': inv.name,
            'operand': inv.operand,
            'assumed': bool(getattr(inv, 'assumed', False)),
        })

    # State elements
    for state in getattr(ast_module, 'state', []):
        data_type = _serialize_type(state.type)
        sibling_depth = getattr(state, 'depth', None)
        if state.kind == "memory" and sibling_depth is not None \
                and not data_type.startswith("memory(") \
                and not data_type.startswith("array("):
            # Sibling-form flat memory: type: "bits<N>" + depth: D beside it.
            data_type = f"memory({data_type}, {sibling_depth})"
        spec_mod.state_ops.append(SpecStateOp(
            state_name=state.name,
            kind=state.kind,
            data_type=data_type,
            initial=state.initial,
            attributes=getattr(state, 'attributes', [])
))

    # Rules
    for rule in getattr(ast_module, 'rules', []):
        spec_mod.rule_ops.append(SpecRuleOp(
            rule_name=rule.name,
            condition=rule.condition,
            actions=rule.action,
            priority=getattr(rule, 'priority', None),
            rule_attributes=getattr(rule, 'attributes', [])
))

    # Properties
    for prop in getattr(ast_module, 'properties', []):
        expr = prop.expression   # TemporalExpr object
        spec_mod.property_ops.append(SpecPropertyOp(
            prop_name=prop.name,
            kind=prop.kind,
            expression={
                'kind': expr.kind,
                'operand': expr.operand,
                'left': getattr(expr, 'left', None),
                'right': getattr(expr, 'right', None),
                'bound': getattr(expr, 'bound', None),
                'reference': getattr(expr, 'reference', None),
                'independent_of': getattr(expr, 'independent_of', None),
                'rule': getattr(expr, 'rule', None)
            },
            assumes=prop.assumes,
            guarantees=prop.guarantees
))

    # Directives
    for directive in getattr(ast_module, 'directives', []):
        spec_mod.directive_ops.append(SpecDirectiveOp(
            directive_name=directive.name,
            kind=directive.type,  # AST uses "type" for assume/assert/cover
            expression=directive.expression,
            clock=getattr(directive, 'clock', None),
            severity=getattr(directive, 'severity', 'error')
))

    # Schedule
    schedule = getattr(ast_module, 'schedule', None)
    if schedule is not None:
        spec_mod.schedule_op = SpecScheduleOp(
            kind=schedule.kind,
            rule_order=schedule.rule_order,
            conflict_sets=schedule.conflict_sets
)

    # Proof obligations (stored as dicts for now; may later become structured)
    for po in getattr(ast_module, 'proof_obligations', []):
        spec_mod.proof_obligations.append({
            'property': po.property,
            'status': po.status,
            'engine': po.engine,
            'backend': po.backend,
            'assumes': po.assumes,
            'guarantees': po.guarantees,
            'metadata': po.metadata,
            'confidence': po.confidence,
            'feedback': [{'iteration': fb.iteration, 'error': fb.error, 'resolution': fb.resolution}
                         for fb in getattr(po, 'feedback', [])]
        })

    # Top-level metadata
    if hasattr(ast_module, 'metadata') and ast_module.metadata:
        spec_mod.metadata = {
            'engine': ast_module.metadata.engine,
            'options': ast_module.metadata.options
        }

    logger.debug("Converted AST module '%s' to SpecModule", spec_mod.name)
    return spec_mod


def _serialize_type(type_spec) -> str:
    """Convert a type spec (string or dict) to a canonical string representation."""
    if isinstance(type_spec, str):
        return type_spec
    if isinstance(type_spec, dict):
        kind = type_spec.get('type', '')
        if kind == 'memory':
            elem = type_spec.get('elem', 'bits<32>')
            depth = type_spec.get('depth', '?')
            return f"memory({elem}, {depth})"
        if kind == 'array':
            elem = type_spec.get('elem', 'bits<8>')
            size = type_spec.get('size', '?')
            return f"array({elem}, {size})"
        if kind == 'enum':
            values = type_spec.get('values', [])
            return f"enum({', '.join(values)})"
        if kind == 'struct':
            fields = type_spec.get('fields', {})
            field_strs = [f"{k}:{v}" for k, v in fields.items()]
            return f"struct({{{', '.join(field_strs)}}})"
        if 'depth' in type_spec or 'size' in type_spec:
            # Flat memory form: {"type": "bits<N>", "depth": D} — the element
            # type is `kind` and the depth must survive into the SpecModule
            # (the SAT-gate bridge derives the address width from it).
            depth = type_spec.get('depth') or type_spec.get('size') or 0
            return f"memory({kind}, {depth})"
        return str(kind) if kind else str(type_spec)
    return str(type_spec)


def _convert_parameters(params) -> Dict[str, Any]:
    """Convert list of Parameter AST objects to a dict."""
    return {p.name: {'type': p.type, 'default': p.default} for p in params}


def _convert_clocks(clocks) -> List[Dict[str, Any]]:
    """Convert list of Clock AST objects to dicts."""
    return [{'name': c.name, 'edge': c.edge, 'period': c.period} for c in clocks]


def _convert_resets(resets) -> List[Dict[str, Any]]:
    """Convert list of Reset AST objects to dicts."""
    return [{
        'name': r.name,
        'polarity': r.polarity,
        'async': getattr(r, 'async_reset', False),
        'affects': r.affects
    } for r in resets]


def _convert_interface(iface) -> Interface:
    """Convert an AST Interface to a dialect Interface object."""
    return Interface(
        name=iface.name,
        direction=iface.direction,
        data_type=_serialize_type(iface.type),
        protocol=getattr(iface, 'protocol', None)
)


def _convert_types(types) -> List[Dict[str, Any]]:
    """Convert user-defined types (enum/struct) to dicts."""
    result = []
    for t in types:
        entry = {
            'name': t.name,
            'kind': t.kind
        }
        if t.kind == 'enum':
            entry['values'] = t.values
            entry['encoding'] = t.encoding
        elif t.kind == 'struct':
            entry['fields'] = t.fields
        result.append(entry)
    return result


def _convert_components(components) -> List[Dict[str, Any]]:
    """Convert component instances to dicts."""
    return [{
        'name': c.name,
        'module': c.module,
        'parameters': c.parameters,
        'port_map': c.port_map
    } for c in components]


def _convert_fairness(fairness) -> List[Dict[str, Any]]:
    """Convert fairness constraints to dicts."""
    return [{
        'name': f.name,
        'type': f.type,
        'condition': f.condition
    } for f in fairness]
